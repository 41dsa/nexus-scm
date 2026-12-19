"""P47 AI 中心 / 企业知识库测试。

覆盖：文档录入与来源/范围/有效期、审核通过才进入检索索引、驳回与自审拒绝、
到期退出检索与续期、同来源新修订替代旧版、撤回后不再进入新答案且历史引用标失效、
组织/权限隔离、关键字/状态过滤、游标分页与错误校验。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.core.ai_knowledge import retrieve_authorized_sources
from app.core.storage import LocalObjectStore, compute_checksum
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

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


def _row(seeded: Seeded, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        row = conn.execute(text(sql), params).mappings().first()
        return dict(row) if row is not None else None


@pytest.fixture
def knowledge_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("creator", "reviewer", "viewer", "noperm", "other_creator"):
        seeded.create_person(person)
    seeded.grant(
        "creator",
        "HQ",
        "knowledge_creator",
        ["knowledge.read", "knowledge.create", "knowledge.review"],
        ["*"],
    )
    seeded.grant(
        "reviewer",
        "HQ",
        "knowledge_reviewer",
        ["knowledge.read", "knowledge.review", "knowledge.revoke"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "knowledge_viewer", ["knowledge.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_creator",
        "OTHER",
        "other_knowledge_admin",
        ["knowledge.read", "knowledge.create", "knowledge.review", "knowledge.revoke"],
        ["*"],
    )

    def create_file(
        org_code: str = "HQ",
        content: bytes = "库存覆盖知识：可用库存低于安全量时进入缺料核查。".encode(),
        *,
        scanned: bool = True,
        digest_override: str | None = None,
    ) -> uuid.UUID:
        file_id = uuid.uuid4()
        object_key = f"{seeded.tenant_id}/{seeded.orgs[org_code]}/{file_id}"
        digest_value = digest_override or compute_checksum(content)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, 'internal', :retain, false)
            """,
            {
                "t": str(seeded.tenant_id),
                "id": str(file_id),
                "org": str(seeded.orgs[org_code]),
                "key": object_key,
                "digest": digest_value,
                "retain": (datetime.now(UTC) + timedelta(days=30)).date(),
            },
        )
        store = LocalObjectStore()
        store.put_bytes(file_id, content)
        if scanned:
            _run(
                seeded,
                """
                INSERT INTO gov.job
                  (tenant_id, org_id, actor_id, job_key, kind, state, attempts)
                VALUES (:t, :org, :actor, :key, 'files.scan', 'succeeded', 1)
                """,
                {
                    "t": str(seeded.tenant_id),
                    "org": str(seeded.orgs[org_code]),
                    "actor": str(seeded.people["creator"]),
                    "key": f"files.scan:{file_id}",
                },
            )
        return file_id

    return {"seeded": seeded, "create_file": create_file}


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "creator",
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
        "/api/knowledge" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _create_doc(
    env: dict[str, Any],
    *,
    source_key: str,
    rev: int = 1,
    content: bytes = "库存覆盖知识：可用库存低于安全量时进入缺料核查。".encode(),
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    org_code: str = "HQ",
    account: str = "creator",
    scanned: bool = True,
) -> httpx.Response:
    file_id = env["create_file"](org_code, content, scanned=scanned)
    body: dict[str, Any] = {
        "file_id": str(file_id),
        "source_key": source_key,
        "rev": rev,
        "valid_from": (valid_from or datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    }
    if valid_to is not None:
        body["valid_to"] = valid_to.isoformat()
    return _post(env, "/api/knowledge/create", body, account=account, org_code=org_code)


def _review(
    env: dict[str, Any],
    doc_id: str,
    version: int,
    verdict: str,
    *,
    account: str = "reviewer",
    reason: str = "内容核对通过",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    org_code: str = "HQ",
    key: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "id": doc_id,
        "expected_version": version,
        "verdict": verdict,
        "reason": reason,
    }
    if valid_from is not None:
        body["valid_from"] = valid_from.isoformat()
    if valid_to is not None:
        body["valid_to"] = valid_to.isoformat()
    return _post(env, "/api/knowledge/review", body, account=account, org_code=org_code, key=key)


def _revoke(
    env: dict[str, Any],
    doc_id: str,
    version: int,
    reason: str = "政策文件已撤回",
    *,
    account: str = "reviewer",
) -> httpx.Response:
    return _post(
        env,
        "/api/knowledge/revoke",
        {"id": doc_id, "expected_version": version, "reason": reason},
        account=account,
    )


def _create_and_approve(
    env: dict[str, Any],
    *,
    source_key: str,
    rev: int = 1,
    content: bytes = "库存覆盖知识：可用库存低于安全量时进入缺料核查。".encode(),
    valid_to: datetime | None = None,
    org_code: str = "HQ",
    account: str = "creator",
) -> tuple[str, int]:
    created = _create_doc(
        env,
        source_key=source_key,
        rev=rev,
        content=content,
        valid_to=valid_to or datetime.now(UTC) + timedelta(days=30),
        org_code=org_code,
        account=account,
    )
    assert created.status_code == 201, created.text
    doc = created.json()
    approved = _review(
        env,
        doc["id"],
        doc["row_ver"],
        "approve",
        account="reviewer",
        org_code=org_code,
        valid_to=valid_to or datetime.now(UTC) + timedelta(days=30),
    )
    assert approved.status_code == 200, approved.text
    return doc["id"], approved.json()["row_ver"]


def _make_citation(env: dict[str, Any], doc_id: str) -> str:
    seeded: Seeded = env["seeded"]
    agent_id = uuid.uuid4()
    run_id = uuid.uuid4()
    cite_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO ai.agent
          (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
        VALUES (:t, :id, :actor, :name, 1, '{}', 1, 'CNY')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(agent_id),
            "actor": str(seeded.people["creator"]),
            "name": f"cite-agent-{agent_id.hex[:6]}",
        },
    )
    _run(
        seeded,
        """
        INSERT INTO ai.run
          (tenant_id, id, agent_id, actor_id, model, config_hash, cost, currency,
           tokens, outcome, answer)
        VALUES (:t, :id, :agent, :actor, 'mock/nexus-1', 'cite-cfg', 0, 'CNY',
                10, 'ok', '历史回答')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(run_id),
            "agent": str(agent_id),
            "actor": str(seeded.people["creator"]),
        },
    )
    _run(
        seeded,
        """
        INSERT INTO ai.cite
          (tenant_id, id, run_id, doc_id, locator, fragment, source_at, invalid)
        VALUES (:t, :id, :run, :doc, :locator, '历史回答引用片段', :source_at, false)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(cite_id),
            "run": str(run_id),
            "doc": doc_id,
            "locator": f"doc:{doc_id}:chunk:1",
            "source_at": datetime.now(UTC) - timedelta(days=1),
        },
    )
    return str(cite_id)


def _retrieve(env: dict[str, Any], *, org_code: str = "HQ", query: str = "库存") -> list[Any]:
    seeded: Seeded = env["seeded"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            return retrieve_authorized_sources(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs[org_code],
                query=query,
                limit=20,
            )
        finally:
            session.close()


def test_create_review_index_self_review_and_permissions(knowledge_env: dict[str, Any]) -> None:
    seeded: Seeded = knowledge_env["seeded"]
    now = datetime.now(UTC)

    # 非扫描、跨组织、空内容、非法编码、非法有效期均拒绝
    unscanned = _create_doc(knowledge_env, source_key="未扫描文档", scanned=False)
    expected_problem(unscanned, 422, "RULE_FAILED")
    other_file = knowledge_env["create_file"]("OTHER")
    cross = _post(
        knowledge_env,
        "/api/knowledge/create",
        {
            "file_id": str(other_file),
            "source_key": "跨组织文档",
            "rev": 1,
            "valid_from": (now - timedelta(hours=1)).isoformat(),
        },
    )
    expected_problem(cross, 404, "NOT_VISIBLE")
    empty = _create_doc(knowledge_env, source_key="空文档", content=b"   \n ")
    expected_problem(empty, 422, "RULE_FAILED")
    bad_utf8 = _create_doc(knowledge_env, source_key="二进制", content=b"\xff\xfe\x00")
    expected_problem(bad_utf8, 422, "RULE_FAILED")
    bad_dates = _create_doc(
        knowledge_env,
        source_key="非法有效期",
        valid_from=now,
        valid_to=now - timedelta(hours=1),
    )
    expected_problem(bad_dates, 422, "RULE_FAILED")
    file_id = knowledge_env["create_file"]()
    naive = _post(
        knowledge_env,
        "/api/knowledge/create",
        {
            "file_id": str(file_id),
            "source_key": "无时区",
            "rev": 1,
            "valid_from": "2026-12-20T10:00:00",
        },
    )
    expected_problem(naive, 400, "BAD_INPUT")
    expected_problem(
        _create_doc(knowledge_env, source_key="无权限", account="viewer"), 403, "DENIED"
    )

    # 录入草稿：进入待审核，不进入检索索引
    file_id = knowledge_env["create_file"]()
    body = {
        "file_id": str(file_id),
        "source_key": "SOP-库存覆盖-02",
        "rev": 1,
        "valid_from": (now - timedelta(hours=1)).isoformat(),
        "valid_to": (now + timedelta(days=30)).isoformat(),
    }
    key = f"create-{uuid.uuid4().hex}"
    created = _post(knowledge_env, "/api/knowledge/create", body, key=key)
    assert created.status_code == 201, created.text
    doc = created.json()
    assert doc["state"] == "pending"
    assert doc["row_ver"] == 1
    replay = _post(knowledge_env, "/api/knowledge/create", body, key=key)
    assert replay.status_code == 201
    assert replay.json()["id"] == doc["id"]
    duplicate = _post(knowledge_env, "/api/knowledge/create", body)
    expected_problem(duplicate, 409, "CONFLICT")

    db_doc = _row(
        seeded,
        "SELECT state, created_by, reviewer_id, org_id FROM ai.doc WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": doc["id"]},
    )
    assert db_doc is not None
    assert db_doc["state"] == "pending"
    assert db_doc["created_by"] == seeded.people["creator"]
    assert db_doc["reviewer_id"] is None
    assert db_doc["org_id"] == seeded.orgs["HQ"]
    chunk_count = _run(
        seeded,
        "SELECT count(*) FROM ai.chunk WHERE tenant_id = :t AND doc_id = :id",
        {"t": str(seeded.tenant_id), "id": doc["id"]},
    )
    assert chunk_count >= 1

    pending = _get(knowledge_env, params={"id": doc["id"]})
    assert pending.status_code == 200, pending.text
    item = pending.json()["items"][0]
    assert item["state"] == "pending"
    assert item["chunks"] and item["chunks"][0]["content"]
    assert item["fragment"]
    assert item["file_id"] == str(file_id)
    assert item["chunk_count"] == chunk_count
    assert item["digest"].startswith("sha256:")
    assert _retrieve(knowledge_env) == []
    assert _retrieve(knowledge_env, org_code="OTHER") == []

    # 创建人自审被拒绝并留拒绝审计
    self_review = _review(
        knowledge_env,
        doc["id"],
        doc["row_ver"],
        "approve",
        account="creator",
        reason="自审",
    )
    expected_problem(self_review, 403, "DENIED")
    denied = [row for row in seeded.audit_rows() if row["decision"] == "deny"]
    assert any(
        row["operation"] == "knowledge.review" and "创建人不能审核" in row["reason"]
        for row in denied
    )

    # 权限与版本冲突
    expected_problem(
        _review(knowledge_env, doc["id"], doc["row_ver"], "approve", account="viewer"),
        403,
        "DENIED",
    )
    expected_problem(
        _review(knowledge_env, doc["id"], doc["row_ver"] + 3, "approve"),
        409,
        "CONFLICT",
    )

    # 审核通过：仅生效条目进入检索索引
    approved = _review(
        knowledge_env,
        doc["id"],
        doc["row_ver"],
        "approve",
        reason="内容核对通过",
        valid_to=(now + timedelta(days=30)),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "active"
    doc_row = _row(
        seeded,
        "SELECT state, reviewer_id, review_reason, reviewed_at FROM ai.doc "
        "WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": doc["id"]},
    )
    assert doc_row is not None
    assert doc_row["state"] == "active"
    assert doc_row["reviewer_id"] == seeded.people["reviewer"]
    assert doc_row["review_reason"] == "内容核对通过"
    assert doc_row["reviewed_at"] is not None
    sources = _retrieve(knowledge_env)
    assert {source.doc_id for source in sources} == {uuid.UUID(doc["id"])}
    assert _retrieve(knowledge_env, org_code="OTHER") == []
    # 已生效再次审核拒绝
    expected_problem(
        _review(knowledge_env, doc["id"], approved.json()["row_ver"], "approve"),
        409,
        "CONFLICT",
    )

    # 驳回流：不进入索引，不可再次审核
    rejected_doc = _create_doc(
        knowledge_env,
        source_key="SOP-待驳回",
        content="待驳回知识：库存补货必须核对在途。".encode(),
        valid_to=now + timedelta(days=20),
    )
    rejected_body = rejected_doc.json()
    rejected = _review(
        knowledge_env,
        rejected_body["id"],
        rejected_body["row_ver"],
        "reject",
        reason="来源不明，驳回",
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["state"] == "rejected"
    rejected_row = _row(
        seeded,
        "SELECT state, reviewer_id, review_reason FROM ai.doc WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": rejected_body["id"]},
    )
    assert rejected_row is not None
    assert rejected_row["state"] == "rejected"
    assert rejected_row["reviewer_id"] == seeded.people["reviewer"]
    assert rejected_row["review_reason"] == "来源不明，驳回"
    rejected_ids = {
        str(row["id"])
        for row in _get(knowledge_env, params={"state": "rejected", "limit": 50}).json()["items"]
    }
    assert rejected_body["id"] in rejected_ids
    assert {source.doc_id for source in _retrieve(knowledge_env, query="补货")} == set()
    expected_problem(
        _review(knowledge_env, rejected_body["id"], rejected.json()["row_ver"], "approve"),
        409,
        "CONFLICT",
    )


def test_expiry_renewal_supersede_revoke_and_historical_citations(
    knowledge_env: dict[str, Any],
) -> None:
    seeded: Seeded = knowledge_env["seeded"]
    now = datetime.now(UTC)

    # 有效期已结束的草稿不能直接批准，续期后生效
    created = _create_doc(
        knowledge_env,
        source_key="SOP-到期续期-01",
        valid_from=now - timedelta(days=10),
        valid_to=now - timedelta(days=1),
    )
    assert created.status_code == 201, created.text
    doc = created.json()
    expired_approve = _review(knowledge_env, doc["id"], doc["row_ver"], "approve")
    expected_problem(expired_approve, 422, "RULE_FAILED")
    renewed_to = now + timedelta(days=10)
    approved = _review(
        knowledge_env,
        doc["id"],
        doc["row_ver"],
        "approve",
        valid_to=renewed_to,
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "active"
    assert {source.doc_id for source in _retrieve(knowledge_env)} == {uuid.UUID(doc["id"])}

    cite_id = _make_citation(knowledge_env, doc["id"])
    listed = _get(knowledge_env, params={"id": doc["id"]}).json()["items"][0]
    assert listed["citation_count"] == 1
    assert listed["invalid_citation_count"] == 0
    assert listed["citations"][0]["invalid"] is False

    # 到期：退出当前检索，GET 派生 expired；续期必须给新失效时间
    _run(
        seeded,
        "UPDATE ai.doc SET valid_to = :vt WHERE tenant_id = :t AND id = :id",
        {
            "vt": now - timedelta(minutes=1),
            "t": str(seeded.tenant_id),
            "id": doc["id"],
        },
    )
    expired_item = _get(knowledge_env, params={"id": doc["id"]}).json()["items"][0]
    assert expired_item["state"] == "expired"
    assert _retrieve(knowledge_env) == []
    version = expired_item["row_ver"]
    no_dates = _review(knowledge_env, doc["id"], version, "approve", reason="续期")
    expected_problem(no_dates, 422, "RULE_FAILED")
    renewed = _review(
        knowledge_env,
        doc["id"],
        version,
        "approve",
        reason="到期复审续期",
        valid_to=now + timedelta(days=20),
    )
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["state"] == "active"
    assert {source.doc_id for source in _retrieve(knowledge_env)} == {uuid.UUID(doc["id"])}

    # 同来源新修订审核通过：旧修订成为 superseded，历史引用失效
    new_to = now + timedelta(days=60)
    created2 = _create_doc(
        knowledge_env,
        source_key="SOP-到期续期-01",
        rev=2,
        content="库存覆盖知识新版：低于安全量需触发调拨与补货核查。".encode(),
        valid_to=new_to,
    )
    assert created2.status_code == 201, created2.text
    doc2 = created2.json()
    approved2 = _review(
        knowledge_env,
        doc2["id"],
        doc2["row_ver"],
        "approve",
        reason="新版通过",
        valid_to=new_to,
    )
    assert approved2.status_code == 200, approved2.text
    old_item = _get(knowledge_env, params={"id": doc["id"]}).json()["items"][0]
    assert old_item["state"] == "superseded"
    assert old_item["citations"][0]["invalid"] is True
    assert old_item["invalid_citation_count"] == 1
    current_sources = _retrieve(knowledge_env)
    assert {source.doc_id for source in current_sources} == {uuid.UUID(doc2["id"])}

    # 撤回：不再进入新检索，历史引用标失效，旧回答引用显示已失效
    active_id, active_version = _create_and_approve(
        knowledge_env,
        source_key="SOP-撤回政策-01",
        content="政策文件：紧急调拨须先核验可用库存。".encode(),
    )
    cite2 = _make_citation(knowledge_env, active_id)
    assert {source.doc_id for source in _retrieve(knowledge_env, query="政策")} == {
        uuid.UUID(active_id)
    }
    stale = _revoke(knowledge_env, active_id, active_version + 2)
    expected_problem(stale, 409, "CONFLICT")
    expected_problem(
        _revoke(knowledge_env, active_id, active_version, account="viewer"), 403, "DENIED"
    )
    revoked = _revoke(knowledge_env, active_id, active_version, reason="政策文件撤回")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["state"] == "revoked"
    revoked_item = _get(knowledge_env, params={"id": active_id}).json()["items"][0]
    assert revoked_item["state"] == "revoked"
    assert revoked_item["revoke_reason"] == "政策文件撤回"
    assert revoked_item["revoked_at"] is not None
    assert revoked_item["invalid_citation_count"] == 1
    assert revoked_item["citations"][0]["id"] == cite2
    assert revoked_item["citations"][0]["invalid"] is True
    cite_row = _row(
        seeded,
        "SELECT invalid FROM ai.cite WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": cite2},
    )
    assert cite_row is not None and cite_row["invalid"] is True
    assert _retrieve(knowledge_env, query="政策") == []
    assert uuid.UUID(active_id) not in {
        source.doc_id for source in _retrieve(knowledge_env, query="紧急调拨")
    }
    again = _revoke(knowledge_env, active_id, revoked.json()["row_ver"], reason="再次撤回")
    expected_problem(again, 409, "CONFLICT")

    # 待审核条目不能撤回；曾被引用的旧修订引用保持失效
    pending = _create_doc(knowledge_env, source_key="SOP-待审撤回")
    pending_body = pending.json()
    pending_revoke = _revoke(knowledge_env, pending_body["id"], pending_body["row_ver"])
    expected_problem(pending_revoke, 409, "CONFLICT")
    assert _row(
        seeded,
        "SELECT invalid FROM ai.cite WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": cite_id},
    )["invalid"] is True


def test_knowledge_list_filters_pagination_org_and_validation(
    knowledge_env: dict[str, Any],
) -> None:
    seeded: Seeded = knowledge_env["seeded"]
    active_id, active_version = _create_and_approve(
        knowledge_env,
        source_key="SOP-列表生效",
        content="库存覆盖列表检索关键字甲：库存安全线核查。".encode(),
    )
    revoked_id, revoked_version = _create_and_approve(
        knowledge_env,
        source_key="SOP-列表撤回",
        content="库存覆盖列表检索关键字乙：撤回演示。".encode(),
    )
    revoked = _revoke(knowledge_env, revoked_id, revoked_version, reason="列表撤回")
    assert revoked.status_code == 200, revoked.text
    pending = _create_doc(
        knowledge_env,
        source_key="SOP-列表待审",
        content="待审内容关键字丙：尚未进入索引。".encode(),
    )
    pending_body = pending.json()
    # 其他组织条目
    other = _create_doc(
        knowledge_env,
        source_key="SOP-其他组织",
        content="其他组织库存知识。".encode(),
        org_code="OTHER",
        account="other_creator",
    )
    assert other.status_code == 201, other.text

    listed = _get(knowledge_env, params={"limit": 50})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    ids = {item["id"] for item in body["items"]}
    assert active_id in ids
    assert revoked_id in ids
    assert pending_body["id"] in ids
    assert other.json()["id"] not in ids
    assert {item["org_id"] for item in body["items"]} == {str(seeded.orgs["HQ"])}

    # 状态、关键字、id 筛选
    active_only = _get(knowledge_env, params={"state": "active", "limit": 50}).json()
    assert {item["id"] for item in active_only["items"]} == {active_id}
    revoked_only = _get(knowledge_env, params={"state": "revoked", "limit": 50}).json()
    assert {item["id"] for item in revoked_only["items"]} == {revoked_id}
    pending_only = _get(knowledge_env, params={"state": "pending", "limit": 50}).json()
    assert {item["id"] for item in pending_only["items"]} == {pending_body["id"]}
    keyword = _get(knowledge_env, params={"keyword": "关键字甲"}).json()
    assert [item["id"] for item in keyword["items"]] == [active_id]
    keyword_source = _get(knowledge_env, params={"keyword": "列表撤回"}).json()
    assert [item["id"] for item in keyword_source["items"]] == [revoked_id]
    no_match = _get(knowledge_env, params={"keyword": "不存在的关键词"}).json()
    assert no_match["items"] == []
    by_id = _get(knowledge_env, params={"id": active_id})
    assert [item["id"] for item in by_id.json()["items"]] == [active_id]
    expected_problem(_get(knowledge_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")

    # 游标分页
    page1 = _get(knowledge_env, params={"limit": 1})
    first = page1.json()
    assert len(first["items"]) == 1
    assert first["next_cursor"]
    page2 = _get(knowledge_env, params={"limit": 1, "cursor": first["next_cursor"]})
    second = page2.json()
    assert len(second["items"]) == 1
    assert second["items"][0]["id"] != first["items"][0]["id"]

    # 其他组织只见本组织条目
    other_list = _get(knowledge_env, account="other_creator", org_code="OTHER")
    assert [item["id"] for item in other_list.json()["items"]] == [other.json()["id"]]
    # 跨组织审核/撤回不可见
    cross_review = _review(
        knowledge_env,
        other.json()["id"],
        other.json()["row_ver"],
        "approve",
        org_code="OTHER",
        account="other_creator",
    )
    expected_problem(cross_review, 403, "DENIED")  # 创建人自审拒绝
    expected_problem(
        _revoke(knowledge_env, other.json()["id"], other.json()["row_ver"]),
        404,
        "NOT_VISIBLE",
    )

    expected_problem(_get(knowledge_env, account="noperm"), 403, "DENIED")
    expected_problem(_get(knowledge_env, params={"state": "unknown"}), 400, "BAD_INPUT")
    expected_problem(_get(knowledge_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(knowledge_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            knowledge_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    assert active_version > 0
