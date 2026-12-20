"""P57 数据质量测试。

覆盖：按规则扫描并保留原始问题行、坏数据隔离阻断批次、重复扫描不重复建问题、
修正重放校验后保存旧值并进入待复验、未修复直接确认复验不通过时不消除告警、
修正后复验通过保留证据并恢复批次、组织隔离/权限/分页与参数校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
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


@pytest.fixture
def quality_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("operator", "viewer", "noperm", "other_operator"):
        seeded.create_person(person)
    seeded.grant(
        "operator",
        "HQ",
        "quality_operator",
        ["quality.read", "quality.scan", "quality.fix", "quality.verify", "jobs.read"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "quality_viewer", ["quality.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator",
        "OTHER",
        "other_quality_operator",
        ["quality.read", "quality.scan", "quality.fix", "quality.verify", "jobs.read"],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    now = datetime.now(UTC)

    def insert_connector(org_id: str, scope: str) -> uuid.UUID:
        connector_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO gov.connector
              (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
            VALUES (:t, :id, :org, 'WMS', :scope, 'vault://demo/wms', 'daily', 0)
            """,
            {"t": t, "id": str(connector_id), "org": org_id, "scope": scope},
        )
        return connector_id

    connector_hq = insert_connector(hq, "quality-hq")
    connector_other = insert_connector(other, "quality-other")

    def insert_batch(
        connector_id: uuid.UUID,
        *,
        expected: int,
        actual: int,
        state: str = "ready",
        from_seq: int = 1,
        to_seq: int = 3,
        checksum: str | None = None,
    ) -> uuid.UUID:
        batch_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO gov.batch
              (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
            VALUES (:t, :id, :conn, :chk, :from_seq, :to_seq, :expected, :actual, :state)
            """,
            {
                "t": t,
                "id": str(batch_id),
                "conn": str(connector_id),
                "chk": checksum or f"batch-{batch_id.hex[:8]}",
                "from_seq": from_seq,
                "to_seq": to_seq,
                "expected": expected,
                "actual": actual,
                "state": state,
            },
        )
        return batch_id

    batch_id = insert_batch(connector_hq, expected=3, actual=3)
    clean_batch = insert_batch(connector_hq, expected=0, actual=0, from_seq=0, to_seq=0)
    other_batch = insert_batch(connector_other, expected=1, actual=1, to_seq=1)

    # 有效引用对象：一条真实运段
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    for site_id, code in ((s1, "QS1"), (s2, "QS2")):
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": hq, "code": code},
        )
    shipment_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
        VALUES (:t, :id, 'QSHP-1', 'ROAD', '演示承运商')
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
        {
            "t": t,
            "id": str(leg_id),
            "ship": str(shipment_id),
            "origin": str(s1),
            "target": str(s2),
            "planned": now - timedelta(days=1),
        },
    )

    def insert_raw_event(
        batch: uuid.UUID,
        connector: uuid.UUID,
        external: str,
        event_key: str,
        occurred_at: datetime,
        object_key: str,
        checksum: str,
        rev: int = 1,
    ) -> uuid.UUID:
        raw_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO gov.raw_event
              (tenant_id, id, batch_id, connector_id, external, rev, event_key,
               occurred_at, object_key, checksum)
            VALUES (:t, :id, :batch, :conn, :ext, :rev, :key, :occurred, :obj, :chk)
            """,
            {
                "t": t,
                "id": str(raw_id),
                "batch": str(batch),
                "conn": str(connector),
                "ext": external,
                "rev": rev,
                "key": event_key,
                "occurred": occurred_at,
                "obj": object_key,
                "chk": checksum,
            },
        )
        return raw_id

    bad1 = insert_raw_event(
        batch_id,
        connector_hq,
        "BK-BAD1",
        "ev-p57-1",
        now - timedelta(days=2),
        f"logi.leg:{leg_id}",
        "bad-checksum",
    )
    bad2 = insert_raw_event(
        batch_id,
        connector_hq,
        "BK-BAD2",
        "ev-p57-2",
        now - timedelta(days=2),
        f"logi.leg:{uuid.uuid4()}",
        "sha256:" + "a" * 64,
    )
    good = insert_raw_event(
        batch_id,
        connector_hq,
        "BK-OK",
        "ev-p57-3",
        now - timedelta(days=2),
        f"logi.leg:{leg_id}",
        "sha256:" + "b" * 64,
    )
    other_bad = insert_raw_event(
        other_batch,
        connector_other,
        "BK-OTHER",
        "ev-p57-other",
        now - timedelta(days=2),
        f"logi.leg:{leg_id}",
        "bad-other",
    )

    # 行数不一致批次：登记 1 行但没有任何 raw_event
    mismatch_batch = insert_batch(connector_hq, expected=1, actual=1, to_seq=1)

    def make_file(
        content: bytes,
        *,
        org_id: str = hq,
        scanned: bool = True,
        tamper: bool = False,
        classification: str = "quality_fix",
    ) -> uuid.UUID:
        file_id = uuid.uuid4()
        LocalObjectStore().put_bytes(file_id, content)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, :cls, '2027-12-31', false)
            """,
            {
                "t": t,
                "id": str(file_id),
                "org": org_id,
                "key": f"{t}/{org_id}/{file_id}.json",
                "digest": ("0" * 64) if tamper else compute_checksum(content),
                "cls": classification,
            },
        )
        if scanned:
            _run(
                seeded,
                """
                INSERT INTO gov.job
                  (tenant_id, org_id, actor_id, job_key, kind, state, attempts)
                VALUES (:t, :org, :actor, :key, 'files.scan', 'succeeded', 1)
                """,
                {
                    "t": t,
                    "org": org_id,
                    "actor": str(seeded.people["operator"]),
                    "key": f"files.scan:{file_id}",
                },
            )
        return file_id

    fixed_checksum = "sha256:" + "c" * 64
    files = {
        "good_checksum": make_file(
            json.dumps({"checksum": fixed_checksum}).encode(), classification="quality_fix"
        ),
        "bad_checksum": make_file(
            json.dumps({"checksum": "still-bad"}).encode(), classification="quality_fix"
        ),
        "good_object": make_file(
            json.dumps({"object_key": f"logi.leg:{leg_id}"}).encode(),
            classification="quality_fix",
        ),
        "not_json": make_file(b"not-json", classification="quality_fix"),
        "other": make_file(b'{"checksum":"x"}', org_id=other, classification="quality_fix"),
        "unscanned": make_file(
            json.dumps({"checksum": fixed_checksum}).encode(),
            scanned=False,
            classification="quality_fix",
        ),
        "tamper": make_file(
            json.dumps({"checksum": fixed_checksum}).encode(),
            tamper=True,
            classification="quality_fix",
        ),
    }
    return {
        "seeded": seeded,
        "orgs": {"hq": hq, "other": other},
        "batch_id": batch_id,
        "clean_batch": clean_batch,
        "mismatch_batch": mismatch_batch,
        "other_batch": other_batch,
        "raw": {"bad1": bad1, "bad2": bad2, "good": good, "other": other_bad},
        "leg_id": leg_id,
        "files": files,
        "fixed_checksum": fixed_checksum,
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
        "/api/quality" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
    account: str = "operator",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key} if key is not None else {}
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _scan(
    env: dict[str, Any],
    batch_id: uuid.UUID,
    *,
    key: str | None = None,
    account: str = "operator",
    org_code: str = "HQ",
) -> httpx.Response:
    return _post(
        env,
        "/api/quality/scan",
        {"batch_id": str(batch_id)},
        key=key or f"scan-{uuid.uuid4().hex}",
        account=account,
        org_code=org_code,
    )


def _job(env: dict[str, Any], job_id: str, account: str = "operator", org_code: str = "HQ") -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _problem(env: dict[str, Any], business_key: str) -> dict[str, Any]:
    body = _get(env, account="operator", params={"limit": 100}).json()
    return next(item for item in body["items"] if item["business_key"] == business_key)


def test_quality_scan_isolates_bad_rows_preserves_original_and_is_idempotent(
    quality_env: dict[str, Any],
) -> None:
    seeded: Seeded = quality_env["seeded"]
    batch_id = quality_env["batch_id"]

    expected_problem(_get(quality_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _scan(quality_env, batch_id, account="viewer"),
        403,
        "DENIED",
    )
    expected_problem(
        _post(quality_env, "/api/quality/scan", {"batch_id": str(batch_id)}),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _scan(quality_env, batch_id, account="other_operator", org_code="OTHER"),
        404,
        "NOT_VISIBLE",
    )

    key = f"scan-{uuid.uuid4().hex}"
    scan_resp = _scan(quality_env, batch_id, key=key)
    assert scan_resp.status_code == 202, scan_resp.text
    job_id = scan_resp.json()["job_id"]
    job = _job(quality_env, job_id)
    assert job["state"] == "succeeded"
    assert len(job["result_ids"]) == 2

    page = _get(quality_env, account="operator", params={"limit": 100}).json()
    assert page["summary"]["total"] == 2
    assert page["summary"]["open"] == 2
    assert page["summary"]["fixed"] == 0
    assert page["summary"]["verified"] == 0
    assert page["summary"]["blocked_batches"] == 1
    assert page["summary"]["verification_rate"] == "0"
    assert "不会消除质量告警" in page["summary"]["note"]
    items = {item["business_key"]: item for item in page["items"]}
    assert set(items) == {"BK-BAD1", "BK-BAD2"}
    bad1 = items["BK-BAD1"]
    assert bad1["state"] == "open"
    assert bad1["rule_code"] == "invalid_checksum"
    assert bad1["severity"] == "error"
    assert bad1["original_ref"] == f"raw_event:{quality_env['raw']['bad1']}"
    assert bad1["batch_id"] == str(batch_id)
    assert bad1["owner_id"] == str(seeded.people["operator"])
    assert "校验和格式无效" in bad1["result"]
    original = json.loads(bad1["original_value"])
    assert original["checksum"] == "bad-checksum"
    assert original["external"] == "BK-BAD1"
    assert bad1["digest"].startswith("sha256:")
    bad2 = items["BK-BAD2"]
    assert bad2["rule_code"] == "orphan_reference"
    assert "引用的业务对象不存在" in bad2["result"]
    assert json.loads(bad2["original_value"])["checksum"] == "sha256:" + "a" * 64

    # 坏数据已隔离：批次阻断暂停自动动作
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        batch_state = conn.execute(
            text("SELECT state FROM gov.batch WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(batch_id)},
        ).scalar_one()
    assert batch_state == "blocked"
    batch_brief = next(b for b in page["batches"] if b["id"] == str(batch_id))
    assert batch_brief["problem_count"] == 2
    assert batch_brief["state"] == "blocked"
    assert quality_env["files"]["good_checksum"] is not None
    assert page["files"] and all(f["classification"] == "quality_fix" for f in page["files"])

    # 幂等回放返回同一任务；同键异载荷 409
    replay = _scan(quality_env, batch_id, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(
        _scan(quality_env, quality_env["clean_batch"], key=key),
        409,
        "CONFLICT",
    )
    # 重复扫描不重复创建问题行，保留原问题行标识
    rescan = _scan(quality_env, batch_id)
    assert rescan.status_code == 202
    rescan_job = _job(quality_env, rescan.json()["job_id"])
    assert rescan_job["state"] == "succeeded"
    page2 = _get(quality_env, account="operator", params={"limit": 100}).json()
    assert page2["summary"]["total"] == 2
    assert {item["id"] for item in page2["items"]} == {bad1["id"], bad2["id"]}

    # 干净批次扫描无问题保持 ready
    clean = _scan(quality_env, quality_env["clean_batch"])
    assert clean.status_code == 202
    clean_job = _job(quality_env, clean.json()["job_id"])
    assert clean_job["state"] == "succeeded" and clean_job["result_ids"] == []
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        clean_state = conn.execute(
            text("SELECT state FROM gov.batch WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(quality_env["clean_batch"])},
        ).scalar_one()
    assert clean_state == "ready"

    # 批次行数不一致规则
    mismatch = _scan(quality_env, quality_env["mismatch_batch"]).json()
    mismatch_job = _job(quality_env, mismatch["job_id"])
    assert mismatch_job["state"] == "succeeded" and len(mismatch_job["result_ids"]) == 1
    mismatch_item = _problem(quality_env, f"batch:{quality_env['mismatch_batch']}")
    assert mismatch_item["rule_code"] == "batch_count_mismatch"
    assert mismatch_item["state"] == "open"

    # 组织隔离：其他组织扫描只产生本组织问题，HQ 不可见
    other_scan = _scan(
        quality_env,
        quality_env["other_batch"],
        account="other_operator",
        org_code="OTHER",
    )
    assert other_scan.status_code == 202
    other_job = _job(quality_env, other_scan.json()["job_id"], account="other_operator", org_code="OTHER")
    assert other_job["state"] == "succeeded" and len(other_job["result_ids"]) == 1
    other_page = _get(quality_env, account="other_operator", org_code="OTHER", params={"limit": 100}).json()
    assert [item["business_key"] for item in other_page["items"]] == ["BK-OTHER"]
    assert other_page["summary"]["blocked_batches"] == 1
    hq_page = _get(quality_env, account="operator", params={"limit": 100}).json()
    assert all(item["business_key"] != "BK-OTHER" for item in hq_page["items"])

    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "quality.scan" and row["decision"] == "allow"
    ]
    assert audits and any("暂停" in row["reason"] for row in audits)


def test_quality_fix_replay_verify_boundary_and_restore_batch(
    quality_env: dict[str, Any],
) -> None:
    seeded: Seeded = quality_env["seeded"]
    scan = _scan(quality_env, quality_env["batch_id"])
    assert scan.status_code == 202
    assert _job(quality_env, scan.json()["job_id"])["state"] == "succeeded"
    bad1 = _problem(quality_env, "BK-BAD1")
    bad2 = _problem(quality_env, "BK-BAD2")
    files = quality_env["files"]

    # 不修复直接确认复验：未通过复验不能消除质量告警
    verify_fail = _post(
        quality_env,
        "/api/quality/verify",
        {
            "id": bad1["id"],
            "expected_version": bad1["row_ver"],
            "evidence_id": str(files["good_checksum"]),
        },
        key=f"verify-{uuid.uuid4().hex}",
    )
    assert verify_fail.status_code == 202, verify_fail.text
    verify_job = _job(quality_env, verify_fail.json()["job_id"])
    assert verify_job["state"] == "failed"
    assert verify_job["error"]["code"] == "QUALITY_VERIFY_FAILED"
    assert "复验未通过" in verify_job["error"]["message"]
    after_fail = _problem(quality_env, "BK-BAD1")
    assert after_fail["state"] == "open"
    assert "复验未通过" in after_fail["result"]
    assert after_fail["row_ver"] == bad1["row_ver"] + 1
    assert after_fail["evidence_id"] == str(files["good_checksum"])
    assert "verified_at" not in after_fail

    # 修正权限/校验错误
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": bad1["id"],
                "expected_version": bad1["row_ver"],
                "file_id": str(files["good_checksum"]),
                "reason": "修复",
            },
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": bad1["id"],
                "expected_version": after_fail["row_ver"],
                "file_id": str(files["good_checksum"]),
                "reason": "修复",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": bad1["id"],
                "expected_version": bad1["row_ver"],
                "file_id": str(files["good_checksum"]),
                "reason": "修复",
            },
            key=f"stale-{uuid.uuid4().hex}",
        ),
        409,
        "CONFLICT",
    )
    for bad_file_key in ("other", "unscanned", "tamper"):
        expected_problem(
            _post(
                quality_env,
                "/api/quality/fix",
                {
                    "id": bad1["id"],
                    "expected_version": after_fail["row_ver"],
                    "file_id": str(files[bad_file_key]),
                    "reason": "修复",
                },
                key=f"file-{bad_file_key}-{uuid.uuid4().hex}",
            ),
            422,
            "RULE_FAILED",
        )
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": bad1["id"],
                "expected_version": after_fail["row_ver"],
                "file_id": str(files["not_json"]),
                "reason": "修复",
            },
            key=f"notjson-{uuid.uuid4().hex}",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": str(uuid.uuid4()),
                "expected_version": 1,
                "file_id": str(files["good_checksum"]),
                "reason": "不存在",
            },
            key=f"missing-{uuid.uuid4().hex}",
        ),
        404,
        "NOT_VISIBLE",
    )

    # 修正文件仍未通过校验：任务失败且原记录与问题行不变
    fix_bad = _post(
        quality_env,
        "/api/quality/fix",
        {
            "id": bad1["id"],
            "expected_version": after_fail["row_ver"],
            "file_id": str(files["bad_checksum"]),
            "reason": "尝试错误修复",
        },
        key=f"fixbad-{uuid.uuid4().hex}",
    )
    assert fix_bad.status_code == 202, fix_bad.text
    fix_bad_job = _job(quality_env, fix_bad.json()["job_id"])
    assert fix_bad_job["state"] == "failed"
    assert fix_bad_job["error"]["code"] == "QUALITY_FIX_INVALID"
    assert "校验和格式无效" in fix_bad_job["error"]["message"]
    still_open = _problem(quality_env, "BK-BAD1")
    assert still_open["state"] == "open" and still_open["row_ver"] == after_fail["row_ver"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        checksum_before = conn.execute(
            text("SELECT checksum FROM gov.raw_event WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(quality_env["raw"]["bad1"])},
        ).scalar_one()
    assert checksum_before == "bad-checksum"
    assert quality_env["fixed_checksum"] != "bad-checksum"

    # 正确修正并重放：更新 raw_event、保存旧值/修正值/证据/重放摘要，进入待复验
    fix_key = f"fix-{uuid.uuid4().hex}"
    fix_good = _post(
        quality_env,
        "/api/quality/fix",
        {
            "id": bad1["id"],
            "expected_version": after_fail["row_ver"],
            "file_id": str(files["good_checksum"]),
            "reason": "按承运回执修正校验和",
        },
        key=fix_key,
    )
    assert fix_good.status_code == 202, fix_good.text
    fix_good_job = _job(quality_env, fix_good.json()["job_id"])
    assert fix_good_job["state"] == "succeeded"
    assert fix_good_job["result_ids"] == [bad1["id"]]
    fixed = _problem(quality_env, "BK-BAD1")
    assert fixed["state"] == "fixed"
    assert "已修正并重放" in fixed["result"]
    assert fixed["fixed_value"] == json.dumps({"checksum": quality_env["fixed_checksum"]}, ensure_ascii=False)
    assert json.loads(fixed["original_value"])["checksum"] == "bad-checksum"
    assert fixed["evidence_id"] == str(files["good_checksum"])
    assert fixed["fixed_by"] == str(seeded.people["operator"])
    assert fixed["fixed_at"] and fixed["replay_ref"].startswith("sha256:")
    assert fixed["row_ver"] == after_fail["row_ver"] + 1
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        checksum_after = conn.execute(
            text("SELECT checksum FROM gov.raw_event WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(quality_env["raw"]["bad1"])},
        ).scalar_one()
    # 来源表只追加：原始行保持不变，修正值保存在问题叠加层并在重放/复验中生效
    assert checksum_after == "bad-checksum"

    # 幂等同键回放；同键异载荷 409
    fix_replay = _post(
        quality_env,
        "/api/quality/fix",
        {
            "id": bad1["id"],
            "expected_version": after_fail["row_ver"],
            "file_id": str(files["good_checksum"]),
            "reason": "按承运回执修正校验和",
        },
        key=fix_key,
    )
    assert fix_replay.status_code == 202
    assert fix_replay.json()["job_id"] == fix_good.json()["job_id"]
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": bad1["id"],
                "expected_version": after_fail["row_ver"],
                "file_id": str(files["good_object"]),
                "reason": "按承运回执修正校验和",
            },
            key=fix_key,
        ),
        409,
        "CONFLICT",
    )

    # 修正后复验成功：保留证据并进入 verified；批次还有其他问题保持阻断
    verify_ok = _post(
        quality_env,
        "/api/quality/verify",
        {
            "id": bad1["id"],
            "expected_version": fixed["row_ver"],
            "evidence_id": str(files["good_checksum"]),
        },
        key=f"verifyok-{uuid.uuid4().hex}",
    )
    assert verify_ok.status_code == 202, verify_ok.text
    verify_ok_job = _job(quality_env, verify_ok.json()["job_id"])
    assert verify_ok_job["state"] == "succeeded"
    verified = _problem(quality_env, "BK-BAD1")
    assert verified["state"] == "verified"
    assert verified["result"] == "复验通过：校验规则全部通过"
    assert verified["verified_by"] == str(seeded.people["operator"])
    assert verified["verified_at"]
    assert verified["evidence_id"] == str(files["good_checksum"])
    page_mid = _get(quality_env, account="operator", params={"limit": 100}).json()
    assert page_mid["summary"]["verified"] == 1
    assert page_mid["summary"]["open"] == 1
    assert page_mid["summary"]["blocked_batches"] == 1
    batch_mid = next(b for b in page_mid["batches"] if b["id"] == str(quality_env["batch_id"]))
    assert batch_mid["state"] == "blocked" and batch_mid["problem_count"] == 1

    # 修正并复验第二个问题后，批次无剩余问题且行数一致，恢复 ready
    fix2 = _post(
        quality_env,
        "/api/quality/fix",
        {
            "id": bad2["id"],
            "expected_version": bad2["row_ver"],
            "file_id": str(files["good_object"]),
            "reason": "修正引用对象",
        },
        key=f"fix2-{uuid.uuid4().hex}",
    )
    assert fix2.status_code == 202, fix2.text
    assert _job(quality_env, fix2.json()["job_id"])["state"] == "succeeded"
    fixed2 = _problem(quality_env, "BK-BAD2")
    assert fixed2["state"] == "fixed"
    verify2 = _post(
        quality_env,
        "/api/quality/verify",
        {
            "id": bad2["id"],
            "expected_version": fixed2["row_ver"],
            "evidence_id": str(files["good_checksum"]),
        },
        key=f"verify2-{uuid.uuid4().hex}",
    )
    assert verify2.status_code == 202, verify2.text
    assert _job(quality_env, verify2.json()["job_id"])["state"] == "succeeded"
    page_final = _get(quality_env, account="operator", params={"limit": 100}).json()
    assert page_final["summary"]["verified"] == 2
    assert page_final["summary"]["open"] == 0
    assert page_final["summary"]["fixed"] == 0
    assert page_final["summary"]["verification_rate"] == "1"
    assert page_final["summary"]["blocked_batches"] == 0
    batch_final = next(b for b in page_final["batches"] if b["id"] == str(quality_env["batch_id"]))
    assert batch_final["state"] == "ready" and batch_final["problem_count"] == 0
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        state_final = conn.execute(
            text("SELECT state FROM gov.batch WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(quality_env["batch_id"])},
        ).scalar_one()
    assert state_final == "ready"

    # 批次级问题不支持行级修正；审计记录
    mismatch = _scan(quality_env, quality_env["mismatch_batch"]).json()
    assert _job(quality_env, mismatch["job_id"])["state"] == "succeeded"
    batch_problem = _problem(quality_env, f"batch:{quality_env['mismatch_batch']}")
    expected_problem(
        _post(
            quality_env,
            "/api/quality/fix",
            {
                "id": batch_problem["id"],
                "expected_version": batch_problem["row_ver"],
                "file_id": str(files["good_checksum"]),
                "reason": "尝试行级修复批次问题",
            },
            key=f"batchfix-{uuid.uuid4().hex}",
        ),
        422,
        "RULE_FAILED",
    )
    ops = {row["operation"] for row in seeded.audit_rows() if row["decision"] == "allow"}
    assert {"quality.scan", "quality.fix", "quality.verify"} <= ops
    fix_audit = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "quality.fix" and row["decision"] == "allow" and "原始值" in row["reason"]
    ]
    assert fix_audit and "修正值" in fix_audit[-1]["reason"]
    verify_fail_audit = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "quality.verify" and row["reason"].startswith("复验未通过")
    ]
    assert verify_fail_audit and "未消除质量告警" in verify_fail_audit[-1]["reason"]


def test_quality_filters_pagination_and_validation(quality_env: dict[str, Any]) -> None:
    seeded: Seeded = quality_env["seeded"]
    scan = _scan(quality_env, quality_env["batch_id"])
    assert scan.status_code == 202
    assert _job(quality_env, scan.json()["job_id"])["state"] == "succeeded"
    page = _get(quality_env, account="operator", params={"limit": 100}).json()
    items = page["items"]
    assert len(items) == 2
    batch_id = quality_env["batch_id"]

    # 分页稳定不重不漏
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(quality_env, params=params).json()
        collected.extend(item["id"] for item in slice_page["items"])
        assert slice_page["summary"]["total"] == 2
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert len(collected) == 2 and set(collected) == {item["id"] for item in items}

    # 过滤：batch/state/owner/id/时间窗
    by_batch = _get(quality_env, params={"batch_id": str(batch_id)}).json()
    assert len(by_batch["items"]) == 2
    open_only = _get(quality_env, params={"state": "open"}).json()
    assert len(open_only["items"]) == 2
    verified_only = _get(quality_env, params={"state": "verified"}).json()
    assert verified_only["items"] == []
    assert verified_only["summary"]["total"] == 0
    by_owner = _get(quality_env, params={"owner_id": str(seeded.people["operator"])}).json()
    assert len(by_owner["items"]) == 2
    assert _get(quality_env, params={"owner_id": str(uuid.uuid4())}).json()["items"] == []
    single = _get(quality_env, params={"id": items[0]["id"]}).json()
    assert [item["id"] for item in single["items"]] == [items[0]["id"]]
    assert _get(quality_env, params={"id": str(uuid.uuid4())}).json()["items"] == []
    now = datetime.now(UTC)
    window = _get(
        quality_env,
        params={
            "from_at": (now - timedelta(hours=1)).isoformat(),
            "to_at": (now + timedelta(hours=1)).isoformat(),
        },
    ).json()
    assert len(window["items"]) == 2
    assert (
        _get(
            quality_env,
            params={
                "from_at": (now + timedelta(hours=1)).isoformat(),
                "to_at": (now + timedelta(hours=2)).isoformat(),
            },
        ).json()["items"]
        == []
    )

    # 参数与权限校验
    expected_problem(_get(quality_env, params={"state": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(quality_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(quality_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            quality_env,
            params={"from_at": "2026-12-02T00:00:00+00:00", "to_at": "2026-12-01T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(quality_env, account="noperm"), 403, "DENIED")
    # 其他组织只看到自身问题
    other_page = _get(quality_env, account="other_operator", org_code="OTHER").json()
    assert other_page["items"] == []
    assert other_page["summary"]["total"] == 0
