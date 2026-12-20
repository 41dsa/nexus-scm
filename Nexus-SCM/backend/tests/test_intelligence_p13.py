"""P13 外部情报测试。

覆盖：带来源/发布时间/证据地址登记、同名供应商多候选不自动归属、受灾地点匹配
有效供货关系、人工选择唯一主体核实转事件并可反查原情报与核实人、排除保留依据
且不冻结采购、权限/版本/幂等/组织隔离与查询校验。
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


@pytest.fixture
def intel_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("operator", "viewer", "noperm", "other_operator"):
        seeded.create_person(person)
    seeded.grant(
        "operator",
        "HQ",
        "intel_operator",
        [
            "intelligence.read",
            "intelligence.ingest",
            "intelligence.confirm",
            "intelligence.dismiss",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "intel_viewer", ["intelligence.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator",
        "OTHER",
        "other_intel_operator",
        [
            "intelligence.read",
            "intelligence.ingest",
            "intelligence.confirm",
            "intelligence.dismiss",
            "jobs.read",
        ],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    valid_from = datetime(2026, 1, 1, tzinfo=UTC)

    def insert_supplier(org_id: str, legal_no: str, name: str) -> uuid.UUID:
        supplier_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.supplier
              (tenant_id, id, org_id, legal_no, name, state, valid_from)
            VALUES (:t, :id, :org, :legal, :name, 'active', :vf)
            """,
            {"t": t, "id": str(supplier_id), "org": org_id, "legal": legal_no, "name": name, "vf": valid_from},
        )
        return supplier_id

    same1 = insert_supplier(hq, "LEG-SAME-1", "同名电子")
    same2 = insert_supplier(hq, "LEG-SAME-2", "同名电子")
    unique_supplier = insert_supplier(hq, "LEG-UNIQ-1", "华东芯片供应商")
    other_supplier = insert_supplier(other, "LEG-OTHER-1", "同名电子")

    def insert_site(org_id: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": org_id, "code": code},
        )
        return site_id

    site_a = insert_site(hq, "SITE-A")
    site_other = insert_site(other, "SITE-O")
    material_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'M-INTEL', 'EA', 'FAM', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": valid_from},
    )
    material_other = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'M-INTEL-O', 'EA', 'FAM', :vf)
        """,
        {"t": t, "id": str(material_other), "vf": valid_from},
    )

    def insert_source(supplier_id: uuid.UUID, mat: uuid.UUID, site_id: uuid.UUID) -> uuid.UUID:
        source_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.source
              (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
            VALUES (:t, :id, :sup, :mat, :site, 1, :vf)
            """,
            {"t": t, "id": str(source_id), "sup": str(supplier_id), "mat": str(mat), "site": str(site_id), "vf": valid_from},
        )
        return source_id

    src_same1 = insert_source(same1, material_id, site_a)
    src_same2 = insert_source(same2, material_id, site_a)
    src_unique = insert_source(unique_supplier, material_id, site_a)
    insert_source(other_supplier, material_other, site_other)

    def make_file(org_id: str = hq, *, scanned: bool = True, tag: str = "ok") -> uuid.UUID:
        file_id = uuid.uuid4()
        data = f"intel-evidence-{tag}".encode()
        LocalObjectStore().put_bytes(file_id, data)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, 'intel_evidence', '2027-12-31', false)
            """,
            {
                "t": t,
                "id": str(file_id),
                "org": org_id,
                "key": f"{t}/{org_id}/{file_id}.txt",
                "digest": compute_checksum(data),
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
                {"t": t, "org": org_id, "actor": str(seeded.people["operator"]), "key": f"files.scan:{file_id}"},
            )
        return file_id

    files = {
        "ok": make_file(tag="ok"),
        "confirm": make_file(tag="confirm"),
        "unscanned": make_file(scanned=False, tag="unscanned"),
        "other": make_file(org_id=other, tag="other"),
    }
    return {
        "seeded": seeded,
        "people": dict(seeded.people),
        "orgs": {"hq": hq, "other": other},
        "suppliers": {"same1": same1, "same2": same2, "unique": unique_supplier, "other": other_supplier},
        "sites": {"a": site_a, "other": site_other},
        "sources": {"same1": src_same1, "same2": src_same2, "unique": src_unique},
        "files": files,
        "material": material_id,
    }


def _ingest(
    env: dict[str, Any],
    *,
    subject: str,
    event_key: str,
    origin: str = "news-wire",
    observed_at: str = "2026-12-19T10:00:00+00:00",
    evidence_id: Any = None,
    key: str | None = None,
    account: str = "operator",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    effective_key = f"auto-{uuid.uuid4().hex}" if key is None else key
    headers = {"Idempotency-Key": effective_key}
    return call(
        "POST",
        "/api/intelligence/ingest",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body={
            "origin": origin,
            "event_key": event_key,
            "subject": subject,
            "observed_at": observed_at,
            "evidence_id": str(evidence_id if evidence_id is not None else env["files"]["ok"]),
        },
    )


def _list(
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
        "/api/intelligence" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _by_subject(env: dict[str, Any], subject: str) -> dict[str, Any]:
    body = _list(env, account="operator", params={"subject": subject, "limit": 100}).json()
    return next(item for item in body["items"] if item["subject"] == subject)


def test_intelligence_ingest_ambiguous_supplier_location_supply_and_dismiss(
    intel_env: dict[str, Any],
) -> None:
    env = intel_env
    seeded: Seeded = env["seeded"]

    expected_problem(_ingest(env, subject="同名电子", event_key="k1", account="viewer"), 403, "DENIED")
    expected_problem(_ingest(env, subject="同名电子", event_key="k1", key=""), 400, "BAD_INPUT")
    expected_problem(
        _ingest(env, subject="同名电子", event_key="k1", evidence_id=env["files"]["unscanned"]),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _ingest(env, subject="同名电子", event_key="k1", evidence_id=env["files"]["other"]),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _ingest(env, subject="同名电子", event_key="k1", observed_at="2026-12-19T10:00:00"),
        422,
        "RULE_FAILED",
    )

    # 同名供应商：两个候选不得自动归属，置信度降低并提示人工消歧
    key = f"ingest-{uuid.uuid4().hex}"
    ingested = _ingest(env, subject="同名电子", event_key="intel-key-1", key=key)
    assert ingested.status_code == 201, ingested.text
    body = ingested.json()
    assert body["state"] == "pending"
    assert body["row_ver"] == 1
    signal_id = body["id"]
    replay = _ingest(env, subject="同名电子", event_key="intel-key-1", key=key)
    assert replay.status_code == 201 and replay.json() == body
    expected_problem(
        _ingest(env, subject="同名电子", event_key="intel-key-1", key=f"diff-{uuid.uuid4().hex}"),
        409,
        "CONFLICT",
    )

    page = _list(env, account="operator", params={"limit": 100}).json()
    assert page["summary"]["pending"] == 1
    assert page["summary"]["ambiguous"] == 1
    item = _by_subject(env, "同名电子")
    assert item["id"] == signal_id
    assert item["state"] == "pending"
    assert item["origin"] == "news-wire"
    assert item["observed_at"] == "2026-12-19T10:00:00+00:00"
    assert item["confidence"] == "0.5"
    assert set(item["candidate_ids"]) == {
        str(env["suppliers"]["same1"]),
        str(env["suppliers"]["same2"]),
    }
    assert str(env["suppliers"]["other"]) not in item["candidate_ids"]
    assert str(env["suppliers"]["unique"]) not in item["candidate_ids"]
    assert len(item["matches"]) == 2
    matches = {match["id"]: match for match in item["matches"]}
    for supplier_id in (env["suppliers"]["same1"], env["suppliers"]["same2"]):
        match = matches[str(supplier_id)]
        assert match["subject_type"] == "supplier"
        assert match["name"] == "同名电子"
        assert any("名称与情报主体匹配" in reason for reason in match["reasons"])
        assert len(match["supply_relations"]) == 1
        relation = match["supply_relations"][0]
        assert relation["site_id"] == str(env["sites"]["a"])
        assert relation["site_code"] == "SITE-A"
        assert relation["active"] is True
        assert "在供关系在发布时点有效" in relation["reason"]
    assert item["evidence_id"] == str(env["files"]["ok"])
    assert item["evidence_url"] == f"/api/files/{env['files']['ok']}/download"
    assert "risk_id" not in item
    assert "subject_id" not in item
    assert item["digest"].startswith("sha256:")
    assert "不自动归属" in page["summary"]["note"]

    # 受灾地点：匹配节点并列出所有有效供货关系及原因，唯一候选置信度较高
    site_ingested = _ingest(env, subject="SITE-A 受灾", event_key="intel-key-loc")
    assert site_ingested.status_code == 201, site_ingested.text
    site_item = _by_subject(env, "SITE-A 受灾")
    assert site_item["candidate_ids"] == [str(env["sites"]["a"])]
    assert site_item["confidence"] == "0.9"
    site_match = site_item["matches"][0]
    assert site_match["subject_type"] == "site"
    assert site_match["code"] == "SITE-A"
    assert any("节点编码匹配" in reason for reason in site_match["reasons"])
    relation_suppliers = {rel["supplier_id"] for rel in site_match["supply_relations"]}
    assert relation_suppliers == {
        str(env["suppliers"]["same1"]),
        str(env["suppliers"]["same2"]),
        str(env["suppliers"]["unique"]),
    }
    assert len(site_item["supply_relations"]) == 3

    # 排除：保留依据且不冻结任何供应商
    dismiss_key = f"dismiss-{uuid.uuid4().hex}"
    dismissed = call(
        "POST",
        "/api/intelligence/dismiss",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": dismiss_key},
        json_body={"id": signal_id, "expected_version": 1, "reason": "同名主体无法归属，排除"},
    )
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["state"] == "dismissed"
    assert dismissed.json()["row_ver"] == 2
    replay_dismiss = call(
        "POST",
        "/api/intelligence/dismiss",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": dismiss_key},
        json_body={"id": signal_id, "expected_version": 1, "reason": "同名主体无法归属，排除"},
    )
    assert replay_dismiss.status_code == 200 and replay_dismiss.json() == dismissed.json()
    expected_problem(
        call(
            "POST",
            "/api/intelligence/dismiss",
            token=seeded.token("operator", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"d2-{uuid.uuid4().hex}"},
            json_body={"id": signal_id, "expected_version": 1, "reason": "重复排除"},
        ),
        409,
        "CONFLICT",
    )
    dismissed_item = _by_subject(env, "同名电子")
    assert dismissed_item["state"] == "dismissed"
    assert dismissed_item["dismiss_reason"] == "同名主体无法归属，排除"
    assert dismissed_item["dismissed_by"] == str(seeded.people["operator"])
    assert dismissed_item["dismissed_at"]
    assert "risk_id" not in dismissed_item
    # 供应商状态未被冻结/修改
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        states = conn.execute(
            text(
                "SELECT state FROM buy.supplier WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[]))"
            ),
            {
                "t": str(seeded.tenant_id),
                "ids": [str(env["suppliers"]["same1"]), str(env["suppliers"]["same2"])],
            },
        ).scalars().all()
    assert set(states) == {"active"}
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "intelligence.dismiss" and row["decision"] == "allow"
    ]
    assert audits and "不修改或冻结" in audits[0]["reason"]


def test_intelligence_confirm_requires_unique_subject_links_risk_and_org_isolation(
    intel_env: dict[str, Any],
) -> None:
    env = intel_env
    seeded: Seeded = env["seeded"]
    assert _ingest(env, subject="同名电子", event_key="confirm-key").status_code == 201
    item = _by_subject(env, "同名电子")
    assert item["state"] == "pending"
    signal_id = item["id"]

    # 非法/非候选主体、无证据、无权限、版本冲突
    for bad_subject in (uuid.uuid4(), env["sites"]["a"]):
        expected_problem(
            call(
                "POST",
                "/api/intelligence/confirm",
                token=seeded.token("operator", org_codes=["HQ"]),
                org_id=seeded.orgs["HQ"],
                headers={"Idempotency-Key": f"bad-{uuid.uuid4().hex}"},
                json_body={
                    "id": signal_id,
                    "expected_version": 1,
                    "subject_id": str(bad_subject),
                    "evidence_id": str(env["files"]["confirm"]),
                },
            ),
            422,
            "RULE_FAILED",
        )
    expected_problem(
        call(
            "POST",
            "/api/intelligence/confirm",
            token=seeded.token("viewer", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"v-{uuid.uuid4().hex}"},
            json_body={
                "id": signal_id,
                "expected_version": 1,
                "subject_id": str(env["suppliers"]["same1"]),
                "evidence_id": str(env["files"]["confirm"]),
            },
        ),
        403,
        "DENIED",
    )
    expected_problem(
        call(
            "POST",
            "/api/intelligence/confirm",
            token=seeded.token("operator", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"stale-{uuid.uuid4().hex}"},
            json_body={
                "id": signal_id,
                "expected_version": 9,
                "subject_id": str(env["suppliers"]["same1"]),
                "evidence_id": str(env["files"]["confirm"]),
            },
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        call(
            "POST",
            "/api/intelligence/confirm",
            token=seeded.token("operator", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"ev-{uuid.uuid4().hex}"},
            json_body={
                "id": signal_id,
                "expected_version": 1,
                "subject_id": str(env["suppliers"]["same1"]),
                "evidence_id": str(env["files"]["unscanned"]),
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 核实并选择唯一主体
    confirm_key = f"confirm-{uuid.uuid4().hex}"
    confirm_body = {
        "id": signal_id,
        "expected_version": 1,
        "subject_id": str(env["suppliers"]["same1"]),
        "evidence_id": str(env["files"]["confirm"]),
    }
    confirmed = call(
        "POST",
        "/api/intelligence/confirm",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": confirm_key},
        json_body=confirm_body,
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["state"] == "confirmed"
    assert confirmed.json()["row_ver"] == 2
    replay = call(
        "POST",
        "/api/intelligence/confirm",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers={"Idempotency-Key": confirm_key},
        json_body=confirm_body,
    )
    assert replay.status_code == 200 and replay.json() == confirmed.json()
    expected_problem(
        call(
            "POST",
            "/api/intelligence/confirm",
            token=seeded.token("operator", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"again-{uuid.uuid4().hex}"},
            json_body={**confirm_body, "expected_version": 2},
        ),
        409,
        "CONFLICT",
    )
    after = _by_subject(env, "同名电子")
    assert after["state"] == "confirmed"
    assert after["subject_id"] == str(env["suppliers"]["same1"])
    assert after["matched_type"] == "supplier"
    assert after["matched_name"] == "同名电子"
    assert after["confirmed_by"] == str(seeded.people["operator"])
    assert after["confirmed_at"]
    assert after["evidence_id"] == str(env["files"]["confirm"])
    assert after["verification_task_id"]
    risk_id = after["risk_id"]
    # 新事件反查原情报与核实人，核实任务已创建
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        risk_row = conn.execute(
            text(
                "SELECT org_id, owner_id, fingerprint, level, state FROM risk.risk "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": risk_id},
        ).mappings().one()
        signal_row = conn.execute(
            text(
                "SELECT risk_id, confirmed_by, subject_id, state FROM risk.signal "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": signal_id},
        ).mappings().one()
        task_row = conn.execute(
            text("SELECT id, owner_id, reason FROM risk.task WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": after["verification_task_id"]},
        ).mappings().one()
    assert str(risk_row["org_id"]) == env["orgs"]["hq"]
    assert str(risk_row["owner_id"]) == str(seeded.people["operator"])
    assert signal_id in risk_row["fingerprint"]
    assert int(risk_row["level"]) == 3 and risk_row["state"] == "open"
    assert str(signal_row["risk_id"]) == risk_id
    assert str(signal_row["confirmed_by"]) == str(seeded.people["operator"])
    assert str(signal_row["subject_id"]) == str(env["suppliers"]["same1"])
    assert signal_row["state"] == "confirmed"
    assert str(task_row["owner_id"]) == str(seeded.people["operator"])
    assert signal_id in task_row["reason"] and risk_id in task_row["reason"]
    # 另一同名供应商未被选中，保持 active
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        other_state = conn.execute(
            text("SELECT state FROM buy.supplier WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(env["suppliers"]["same2"])},
        ).scalar_one()
    assert other_state == "active"

    # 未匹配到候选主体的信号不能核实
    assert _ingest(env, subject="完全无关的消息", event_key="nomatch-key").status_code == 201
    none_item = _by_subject(env, "完全无关的消息")
    assert none_item["candidate_ids"] == [] and none_item["confidence"] == "0"
    expected_problem(
        call(
            "POST",
            "/api/intelligence/confirm",
            token=seeded.token("operator", org_codes=["HQ"]),
            org_id=seeded.orgs["HQ"],
            headers={"Idempotency-Key": f"none-{uuid.uuid4().hex}"},
            json_body={
                "id": none_item["id"],
                "expected_version": none_item["row_ver"],
                "subject_id": str(env["suppliers"]["same1"]),
                "evidence_id": str(env["files"]["confirm"]),
            },
        ),
        422,
        "RULE_FAILED",
    )

    # 组织隔离与列表筛选/分页/校验
    other_list = _list(env, account="other_operator", org_code="OTHER").json()
    assert all(item["subject"] != "同名电子" for item in other_list["items"])
    expected_problem(
        call(
            "POST",
            "/api/intelligence/dismiss",
            token=seeded.token("other_operator", org_codes=["OTHER"]),
            org_id=seeded.orgs["OTHER"],
            headers={"Idempotency-Key": f"x-{uuid.uuid4().hex}"},
            json_body={"id": signal_id, "expected_version": 2, "reason": "越权"},
        ),
        404,
        "NOT_VISIBLE",
    )
    page = _list(env, account="operator", params={"state": "confirmed", "limit": 100}).json()
    assert [entry["id"] for entry in page["items"]] == [signal_id]
    assert page["summary"]["confirmed"] == 1
    assert page["files"] and any(f["id"] == str(env["files"]["ok"]) for f in page["files"])
    sliced = _list(env, account="operator", params={"limit": 1}).json()
    assert len(sliced["items"]) == 1 and sliced["next_cursor"]
    page2 = _list(env, account="operator", params={"limit": 1, "cursor": sliced["next_cursor"]}).json()
    assert len(page2["items"]) == 1
    expected_problem(_list(env, account="noperm"), 403, "DENIED")
    expected_problem(_list(env, params={"state": "bad"}), 400, "BAD_INPUT")
    expected_problem(_list(env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(_list(env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "intelligence.confirm" and row["decision"] == "allow"
    ]
    assert audits and "反查原情报" in audits[0]["reason"]
