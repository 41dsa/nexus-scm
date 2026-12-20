"""P55 数据接入测试。

覆盖：模板列映射识别；逐行重复/未知单位/外键/负数预校验与差异分类（新增/更新/冲突/拒绝）；
相同文件摘要返回原批次且不重复写入；提交前重新验证目标修订号，预览后并发库存变化
要求刷新且零写入；整批拒绝错误文件零写入；提交后写入库存、追加变更 raw_event 并封存
对账；版本/摘要/快照/幂等/权限/组织隔离与列表过滤分页。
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
            "manifest": f"manifest-im-{snapshot_id.hex[:6]}",
            "archive": f"archive-im-{snapshot_id.hex[:6]}",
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
def import_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("operator", "viewer", "noperm", "other_operator"):
        seeded.create_person(person)
    actions = [
        "imports.preview",
        "imports.commit",
        "imports.read",
        "jobs.read",
    ]
    seeded.grant("operator", "HQ", "data_manager", actions, ["*"])
    seeded.grant("viewer", "HQ", "import_viewer", ["imports.read", "jobs.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_operator", "OTHER", "other_data_manager", actions, ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    connector_id = uuid.uuid4()
    other_connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'import-scope', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'OTHER', 'other-scope', 'vault://demo/other', 'daily', 0)
        """,
        {"t": t, "id": str(other_connector_id), "org": other},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-im', 1, 10, 10, 10, 'ready')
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

    def insert_material(code: str, uom: str = "EA") -> uuid.UUID:
        material_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, :uom, 'chip', :vf)
            """,
            {
                "t": t,
                "id": str(material_id),
                "code": code,
                "uom": uom,
                "vf": datetime(2025, 1, 1, tzinfo=UTC),
            },
        )
        return material_id

    def insert_site(org_code: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": str(seeded.orgs[org_code]), "code": code},
        )
        return site_id

    def insert_stock(
        site_id: uuid.UUID,
        material_id: uuid.UUID,
        bin_code: str,
        lot: str,
        good: str,
        blocked: str,
        reserved: str,
        rev: int,
    ) -> uuid.UUID:
        stock_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.stock
              (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
            VALUES (:t, :id, :site, :material, :bin, :lot, :good, :blocked, :reserved, :rev)
            """,
            {
                "t": t,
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

    material1 = insert_material("MCU-1", "EA")
    site1 = insert_site("HQ", "WH-1")
    site2 = insert_site("HQ", "WH-2")
    site_other = insert_site("OTHER", "WO-1")
    stock1 = insert_stock(site1, material1, "A-01", "L1", "100", "10", "20", 1)
    stock2 = insert_stock(site2, material1, "B-01", "L3", "80", "0", "0", 3)

    def make_file(
        csv_text: str,
        *,
        org_id: str = hq,
        classification: str = "stock_adjust_import",
        tamper_digest: bool = False,
    ) -> tuple[uuid.UUID, str]:
        file_id = uuid.uuid4()
        data = csv_text.encode("utf-8-sig")
        checksum = compute_checksum(data)
        registered_digest = "0" * 64 if tamper_digest else checksum
        LocalObjectStore().put_bytes(file_id, data)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, :classification, '2027-12-31', false)
            """,
            {
                "t": t,
                "id": str(file_id),
                "org": org_id,
                "key": f"{t}/{org_id}/{file_id}.csv",
                "digest": registered_digest,
                "classification": classification,
            },
        )
        return file_id, checksum

    header = "物料编码,仓库编码,库位,批号,单位,良品,冻结,占用,修订号,备注\n"
    file_commit, checksum_commit = make_file(
        header
        + "MCU-1,WH-1,A-01,L1,EA,120,5,10,1,更新现有批次\n"
        + "MCU-1,WH-1,A-02,L2,EA,50,0,0,,新增批次\n"
    )
    file_reject, _ = make_file(
        header
        + "MCU-1,WH-1,R1,L1,EA,10,0,0,,重复A\n"
        + "MCU-1,WH-1,R1,L1,EA,20,0,0,,重复B\n"
        + "MCU-1,WH-1,R2,L2,BOX,10,0,0,,未知单位\n"
        + "BAD-MAT,WH-1,R3,L3,EA,10,0,0,,未知物料\n"
        + "MCU-1,WH-1,R4,L4,EA,-5,0,0,,负数\n"
    )
    file_conflict, _ = make_file(
        header + "MCU-1,WH-2,B-01,L3,EA,90,0,0,2,修订号过期\n"
    )
    file_update, _ = make_file(
        header + "MCU-1,WH-2,B-01,L3,EA,90,0,0,3,并发更新\n"
    )
    file_update_refreshed, _ = make_file(
        header + "MCU-1,WH-2,B-01,L3,EA,96,0,0,4,刷新后更新\n"
    )
    file_add, _ = make_file(
        header + "MCU-1,WH-1,Z-99,LZ,EA,10,0,0,,预览后新增目标\n"
    )
    file_other, _ = make_file(
        header + "MCU-1,WO-1,O-01,LO,EA,30,0,0,,其他组织\n", org_id=other
    )
    file_tampered, _ = make_file(header + "MCU-1,WH-1,T-01,LT,EA,10,0,0,,摘要错误\n", tamper_digest=True)

    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "connector_id": connector_id,
        "other_connector_id": other_connector_id,
        "materials": {"m1": material1},
        "sites": {"s1": site1, "s2": site2, "other": site_other},
        "stocks": {"s1": stock1, "s2": stock2},
        "files": {
            "commit": file_commit,
            "reject": file_reject,
            "conflict": file_conflict,
            "update": file_update,
            "update_refreshed": file_update_refreshed,
            "add": file_add,
            "other": file_other,
            "tampered": file_tampered,
        },
        "checksums": {"commit": checksum_commit},
    }


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "operator",
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers={"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"},
        json_body=body,
    )


def _get(
    env: dict[str, Any],
    *,
    account: str = "operator",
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
        "/api/imports" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _job(env: dict[str, Any], job_id: str, *, account: str = "operator", org_code: str = "HQ") -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _preview(
    env: dict[str, Any],
    file_key: str,
    *,
    template: str = "stock_adjust",
    connector_key: str | None = None,
    account: str = "operator",
    org_code: str = "HQ",
    key: str | None = None,
) -> tuple[httpx.Response, str | None]:
    connector_id = (
        env["other_connector_id"] if connector_key == "other" else env["connector_id"]
    )
    resp = _post(
        env,
        "/api/imports/preview",
        {
            "file_id": str(env["files"][file_key]),
            "connector_id": str(connector_id),
            "template": template,
        },
        account=account,
        org_code=org_code,
        key=key,
    )
    batch_id = None
    if resp.status_code == 202:
        job = _job(env, resp.json()["job_id"], account=account, org_code=org_code)
        assert job["state"] == "succeeded"
        batch_id = job["result_ids"][0]
    return resp, batch_id


def _batch(
    env: dict[str, Any],
    batch_id: str,
    *,
    account: str = "operator",
    org_code: str = "HQ",
) -> dict[str, Any]:
    resp = _get(
        env, account=account, org_code=org_code, params={"batch_id": batch_id}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["items"][0]


def _commit(
    env: dict[str, Any],
    item: dict[str, Any],
    *,
    snapshot_id: str | None = None,
    key: str | None = None,
    digest: str | None = None,
    expected_version: int | None = None,
    account: str = "operator",
    org_code: str = "HQ",
) -> httpx.Response:
    return _post(
        env,
        "/api/imports/commit",
        {
            "id": item["id"],
            "expected_version": expected_version
            if expected_version is not None
            else item["row_ver"],
            "digest": digest if digest is not None else item["digest"],
            "snapshot_id": snapshot_id or str(env["sealed_snapshot"]),
        },
        account=account,
        org_code=org_code,
        key=key,
    )


def test_import_preview_mapping_validation_duplicate_file_and_errors(
    import_env: dict[str, Any],
) -> None:
    seeded: Seeded = import_env["seeded"]
    files = import_env["files"]

    # 合法文件预检：映射、新增/更新差异与不写库存
    preview_resp, batch_id = _preview(import_env, "commit")
    assert preview_resp.status_code == 202, preview_resp.text
    assert batch_id is not None
    item = _batch(import_env, batch_id)
    assert item["state"] == "validated"
    assert item["template"] == "stock_adjust"
    assert item["expected"] == 2
    assert item["actual"] == 0
    assert item["conflict_count"] == 0
    assert item["checksum"] == import_env["checksums"]["commit"]
    assert item["digest"].startswith("sha256:")
    assert item["counts"] == {"added": 1, "updated": 1, "conflict": 0, "rejected": 0}
    mapping_pairs = {
        (entry["source_column"], entry["target_field"]) for entry in item["mappings"]
    }
    assert ("物料编码", "material_code") in mapping_pairs
    assert ("仓库编码", "site_code") in mapping_pairs
    assert ("库位", "bin_code") in mapping_pairs
    assert ("批号", "lot") in mapping_pairs
    assert ("单位", "unit") in mapping_pairs
    assert ("良品", "good") in mapping_pairs
    assert ("修订号", "target_rev") in mapping_pairs
    assert item["unmapped_source_columns"] == ["备注"]
    rows = {row["row_no"]: row for row in item["rows"]}
    updated = rows[1]
    assert updated["category"] == "updated"
    assert updated["target_action"] == "update"
    assert updated["expected_rev"] == 1
    assert updated["before"]["good"] == "100" and updated["before"]["rev"] == 1
    assert updated["after"] == {"good": "120", "blocked": "5", "reserved": "10"}
    added = rows[2]
    assert added["category"] == "added"
    assert added["target_action"] == "insert"
    assert added["expected_rev"] == 0
    assert added["errors"] == []
    assert item["problems"] == []
    # 预检不写库存/不写 raw_event
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        row = conn.execute(
            text("SELECT good, blocked, reserved, rev FROM logi.stock WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s1"])},
        ).one()
        assert [str(v) for v in row[:3]] == [
            "100.000000",
            "10.000000",
            "20.000000",
        ]
        assert int(row[3]) == 1
        raw_count = conn.execute(
            text("SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t"),
            {"t": str(seeded.tenant_id)},
        ).scalar_one()
        assert raw_count == 0

    # 提交相同文件：返回原批次，不新增批次/问题行
    batch_count_before = _run(
        seeded, "SELECT count(*) FROM gov.batch WHERE tenant_id = :t", {"t": str(seeded.tenant_id)}
    )
    duplicate_resp, duplicate_batch = _preview(import_env, "commit")
    assert duplicate_resp.status_code == 202
    assert duplicate_batch == batch_id
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM gov.batch WHERE tenant_id = :t",
            {"t": str(seeded.tenant_id)},
        )
        == batch_count_before
    )

    # 幂等同键回放与异载荷冲突
    key = f"prev-{uuid.uuid4().hex}"
    first_resp, first_batch = _preview(import_env, "reject", key=key)
    assert first_resp.status_code == 202
    replay_resp, replay_batch = _preview(import_env, "reject", key=key)
    assert replay_resp.status_code == 202
    assert replay_batch == first_batch
    expected_problem(
        _post(
            import_env,
            "/api/imports/preview",
            {
                "file_id": str(import_env["files"]["commit"]),
                "connector_id": str(import_env["connector_id"]),
                "template": "stock_adjust",
            },
            key=key,
        ),
        409,
        "CONFLICT",
    )

    # 错误文件：重复行、未知单位、外键失效、负数全部拒绝，整批拒绝零写入
    reject_item = _batch(import_env, first_batch or "")
    assert reject_item["state"] == "rejected"
    assert reject_item["counts"]["rejected"] == 5
    assert reject_item["conflict_count"] == 5
    assert len(reject_item["problems"]) == 5
    reject_rows = reject_item["rows"]
    assert all(row["category"] == "rejected" for row in reject_rows)
    reasons = " | ".join(" ".join(row["errors"]) for row in reject_rows)
    assert "文件内重复业务键" in reasons
    assert "未知单位" in reasons
    assert "外键失效" in reasons
    assert "非负十进制" in reasons
    commit_reject = _commit(import_env, reject_item)
    body = expected_problem(commit_reject, 422, "RULE_FAILED")
    assert "拒绝行" in body["message"]
    # 冲突文件：预览为冲突并隔离问题，提交要求刷新
    conflict_resp, conflict_batch = _preview(import_env, "conflict")
    assert conflict_resp.status_code == 202
    conflict_item = _batch(import_env, conflict_batch or "")
    assert conflict_item["state"] == "validated"
    assert conflict_item["counts"]["conflict"] == 1
    assert conflict_item["rows"][0]["category"] == "conflict"
    assert "目标修订号不匹配" in conflict_item["rows"][0]["reason"]
    assert len(conflict_item["problems"]) == 1
    commit_conflict = _commit(import_env, conflict_item)
    conflict_body = expected_problem(commit_conflict, 409, "CONFLICT")
    assert "刷新后重新预览" in conflict_body["message"]

    # 模板/文件/权限/组织与参数校验
    expected_problem(_preview(import_env, "commit", template="unknown")[0], 422, "RULE_FAILED")
    expected_problem(_preview(import_env, "tampered")[0], 422, "RULE_FAILED")
    expected_problem(_preview(import_env, "commit", account="viewer")[0], 403, "DENIED")
    expected_problem(
        _preview(import_env, "commit", connector_key="other")[0], 404, "NOT_VISIBLE"
    )
    expected_problem(
        _post(
            import_env,
            "/api/imports/preview",
            {
                "file_id": str(uuid.uuid4()),
                "connector_id": str(import_env["connector_id"]),
                "template": "stock_adjust",
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    no_key = call(
        "POST",
        "/api/imports/preview",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={
            "file_id": str(files["commit"]),
            "connector_id": str(import_env["connector_id"]),
            "template": "stock_adjust",
        },
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    # 列表：权限、过滤、分页、组织隔离与参数错误
    assert _get(import_env, account="viewer").status_code == 200
    expected_problem(_get(import_env, account="noperm"), 403, "DENIED")
    listed = _get(import_env).json()
    assert listed["snapshot_id"] == str(import_env["sealed_snapshot"])
    assert listed["summary"]["batch_count"] == 3
    assert listed["summary"]["validated_count"] == 2
    assert listed["summary"]["rejected_count"] == 1
    assert listed["summary"]["conflict_rows"] == 1
    assert listed["summary"]["rejected_rows"] == 5
    assert any(connector["source_key"] == "ERP" for connector in listed["connectors"])
    assert any(file_entry["id"] == str(import_env["files"]["commit"]) for file_entry in listed["files"])
    rejected_only = _get(import_env, params={"state": "rejected"}).json()
    assert [batch["id"] for batch in rejected_only["items"]] == [first_batch]
    expected_problem(_get(import_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(
        _get(import_env, params={"snapshot_id": str(import_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(import_env, params={"snapshot_id": str(import_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(import_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            import_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_get(import_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(4):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(import_env, params=params).json()
        collected.extend(batch["id"] for batch in slice_page["items"])
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert sorted(collected) == sorted(batch["id"] for batch in listed["items"])

    # 其他组织预检与隔离
    other_resp, other_batch = _preview(
        import_env,
        "other",
        connector_key="other",
        account="other_operator",
        org_code="OTHER",
    )
    assert other_resp.status_code == 202, other_resp.text
    other_item = _batch(
        import_env, other_batch or "", account="other_operator", org_code="OTHER"
    )
    assert other_item["id"] == other_batch
    other_list = _get(import_env, account="other_operator", org_code="OTHER").json()
    assert [batch["id"] for batch in other_list["items"]] == [other_batch]
    assert other_list["snapshot_id"] == str(import_env["other_snapshot"])
    assert all(batch["id"] != other_batch for batch in _get(import_env).json()["items"])
    expected_problem(
        _commit(import_env, other_item, account="operator", org_code="HQ"), 404, "NOT_VISIBLE"
    )


def test_import_commit_revalidation_no_writes_on_concurrent_change_and_replay(
    import_env: dict[str, Any],
) -> None:
    seeded: Seeded = import_env["seeded"]

    # 正常提交：更新+新增写库存、追加 raw_event、封存批次
    preview_resp, batch_id = _preview(import_env, "commit")
    assert preview_resp.status_code == 202
    item = _batch(import_env, batch_id or "")
    assert item["state"] == "validated"
    key = f"commit-{uuid.uuid4().hex}"
    wrong_digest = _commit(import_env, item, digest="sha256:bad", key=f"bad-{uuid.uuid4().hex}")
    expected_problem(wrong_digest, 409, "CONFLICT")
    wrong_version = _commit(
        import_env, item, expected_version=99, key=f"ver-{uuid.uuid4().hex}"
    )
    expected_problem(wrong_version, 409, "CONFLICT")
    expected_problem(
        _commit(import_env, item, snapshot_id=str(import_env["unsealed_snapshot"])),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _commit(import_env, item, snapshot_id=str(import_env["other_snapshot"])),
        404,
        "NOT_VISIBLE",
    )
    no_key = call(
        "POST",
        "/api/imports/commit",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={
            "id": item["id"],
            "expected_version": item["row_ver"],
            "digest": item["digest"],
            "snapshot_id": str(import_env["sealed_snapshot"]),
        },
    )
    expected_problem(no_key, 400, "BAD_INPUT")
    expected_problem(
        _commit(import_env, item, account="viewer"), 403, "DENIED"
    )

    committed = _commit(import_env, item, key=key)
    assert committed.status_code == 202, committed.text
    job_id = committed.json()["job_id"]
    job = _job(import_env, job_id)
    assert job["state"] == "succeeded"
    assert job["result_ids"] == [batch_id]
    after = _batch(import_env, batch_id or "")
    assert after["state"] == "committed"
    assert after["expected"] == 2 and after["actual"] == 2
    assert after["reconciled"] is True
    assert after["committed_by"] == str(seeded.people["operator"])
    assert after["committed_at"] is not None
    assert after["row_ver"] == item["row_ver"] + 1

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        updated_stock = conn.execute(
            text(
                "SELECT good, blocked, reserved, rev FROM logi.stock "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s1"])},
        ).one()
        assert str(updated_stock[0]) == "120.000000"
        assert str(updated_stock[1]) == "5.000000"
        assert str(updated_stock[2]) == "10.000000"
        assert int(updated_stock[3]) == 2
        added_stock = conn.execute(
            text(
                "SELECT good, blocked, reserved, rev FROM logi.stock "
                "WHERE tenant_id = :t AND bin_code = 'A-02' AND lot = 'L2'"
            ),
            {"t": str(seeded.tenant_id)},
        ).one()
        assert str(added_stock[0]) == "50.000000"
        assert int(added_stock[3]) == 1
        raw_rows = conn.execute(
            text(
                "SELECT external, rev, event_key, object_key FROM gov.raw_event "
                "WHERE tenant_id = :t AND batch_id = :b ORDER BY event_key"
            ),
            {"t": str(seeded.tenant_id), "b": batch_id},
        ).all()
        assert len(raw_rows) == 2
        assert {row[0] for row in raw_rows} == {"WH-1|MCU-1|A-01|L1", "WH-1|MCU-1|A-02|L2"}
        assert {int(row[1]) for row in raw_rows} == {2, 1}
        assert all(row[2].startswith(f"import:{batch_id}:") for row in raw_rows)
    assert any(
        row["operation"] == "imports.commit" and row["decision"] == "allow"
        for row in seeded.audit_rows()
    )

    # 提交幂等回放与重复提交拒绝
    replay = _commit(import_env, item, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(_commit(import_env, item), 409, "CONFLICT")
    # 已提交文件再次预检返回原批次
    duplicate_resp, duplicate_batch = _preview(import_env, "commit")
    assert duplicate_resp.status_code == 202
    assert duplicate_batch == batch_id
    assert _batch(import_env, batch_id or "")["state"] == "committed"

    # 边界：预览后并发更新目标库存行，提交必须要求刷新且零写入
    update_resp, update_batch = _preview(import_env, "update")
    assert update_resp.status_code == 202
    update_item = _batch(import_env, update_batch or "")
    assert update_item["state"] == "validated"
    assert update_item["counts"] == {"added": 0, "updated": 1, "conflict": 0, "rejected": 0}
    _run(
        seeded,
        "UPDATE logi.stock SET good = 95, rev = 4 WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s2"])},
    )
    raw_count_before = _run(
        seeded, "SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t", {"t": str(seeded.tenant_id)}
    )
    stale_commit = _commit(import_env, update_item)
    stale_body = expected_problem(stale_commit, 409, "CONFLICT")
    assert "导入前库存已变" in stale_body["message"]
    assert "刷新后重新预览" in stale_body["message"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        unchanged = conn.execute(
            text("SELECT good, rev FROM logi.stock WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s2"])},
        ).one()
        assert str(unchanged[0]) == "95.000000"
        assert int(unchanged[1]) == 4
        assert (
            conn.execute(
                text("SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t"),
                {"t": str(seeded.tenant_id)},
            ).scalar_one()
            == raw_count_before
        )
    stale_after = _batch(import_env, update_batch or "")
    assert stale_after["state"] == "validated"
    assert stale_after["row_ver"] == update_item["row_ver"]
    # 使用刷新后的修订号重新上传修正文件可成功提交
    refreshed_resp, refreshed_batch = _preview(import_env, "update_refreshed")
    assert refreshed_resp.status_code == 202
    refreshed_item = _batch(import_env, refreshed_batch or "")
    assert refreshed_item["counts"]["updated"] == 1
    refreshed_commit = _commit(import_env, refreshed_item)
    assert refreshed_commit.status_code == 202, refreshed_commit.text
    assert _job(import_env, refreshed_commit.json()["job_id"])["state"] == "succeeded"
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        final_stock = conn.execute(
            text("SELECT good, rev FROM logi.stock WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s2"])},
        ).one()
        assert str(final_stock[0]) == "96.000000"
        assert int(final_stock[1]) == 5


def test_import_commit_detects_target_added_deleted_and_zero_write(import_env: dict[str, Any]) -> None:
    seeded: Seeded = import_env["seeded"]

    # 预览为新增，但提交前目标已被其他操作新增 -> 409 刷新，零写入
    add_resp, add_batch = _preview(import_env, "add")
    assert add_resp.status_code == 202
    add_item = _batch(import_env, add_batch or "")
    assert add_item["counts"]["added"] == 1
    _run(
        seeded,
        """
        INSERT INTO logi.stock
          (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
        VALUES (:t, :id, :site, :material, 'Z-99', 'LZ', 5, 0, 0, 1)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(uuid.uuid4()),
            "site": str(import_env["sites"]["s1"]),
            "material": str(import_env["materials"]["m1"]),
        },
    )
    conflict = _commit(import_env, add_item)
    body = expected_problem(conflict, 409, "CONFLICT")
    assert "已新增" in body["message"]
    assert _run(
        seeded,
        "SELECT good FROM logi.stock WHERE tenant_id = :t AND bin_code = 'Z-99' AND lot = 'LZ'",
        {"t": str(seeded.tenant_id)},
    ) is not None
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t",
            {"t": str(seeded.tenant_id)},
        )
        == 0
    )

    # 预览为更新，但提交前目标被删除 -> 409 刷新，零写入
    update_resp, update_batch = _preview(import_env, "update")
    assert update_resp.status_code == 202
    update_item = _batch(import_env, update_batch or "")
    _run(
        seeded,
        "DELETE FROM logi.stock WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(import_env["stocks"]["s2"])},
    )
    deleted = _commit(import_env, update_item)
    deleted_body = expected_problem(deleted, 409, "CONFLICT")
    assert "已不存在" in deleted_body["message"]
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t",
            {"t": str(seeded.tenant_id)},
        )
        == 0
    )
    # 刷新后的新增文件提交成功
    refreshed = _commit(
        import_env,
        _batch(import_env, add_batch or ""),
    )
    expected_problem(refreshed, 409, "CONFLICT")
