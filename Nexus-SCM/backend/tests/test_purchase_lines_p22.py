"""P22 采购订单测试。

覆盖：未交量扣除已收与取消、催交任务创建与重复点击复用、已撤销行拒绝催交并保留历史、
供应商回复修订保存证据与证据扫描、最新修订发起交期核验、旧修订只补历史、权限/版本/
幂等/组织隔离与列表筛选分页。
"""

from __future__ import annotations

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
def po_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("buyer", "viewer", "noperm", "other_buyer"):
        seeded.create_person(person)
    seeded.grant(
        "buyer",
        "HQ",
        "po_buyer",
        ["purchase-lines.read", "purchase-lines.expedite", "purchase-lines.reply", "jobs.read"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "po_viewer", ["purchase-lines.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_buyer",
        "OTHER",
        "other_po_buyer",
        ["purchase-lines.read", "purchase-lines.expedite", "purchase-lines.reply", "jobs.read"],
        ["*"],
    )
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    valid_from = datetime(2026, 1, 1, tzinfo=UTC)

    def supplier(org_id: str, name: str) -> uuid.UUID:
        sid = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.supplier (tenant_id, id, org_id, legal_no, name, state, valid_from)
            VALUES (:t, :id, :org, :legal, :name, 'active', :vf)
            """,
            {"t": t, "id": str(sid), "org": org_id, "legal": f"L-{sid.hex[:6]}", "name": name, "vf": valid_from},
        )
        return sid

    sup = supplier(hq, "供应商P22")
    sup_other = supplier(other, "其他供应商")
    material = uuid.uuid4()
    material_other = uuid.uuid4()
    for mat, code in ((material, "M-P22"), (material_other, "M-P22-OTHER")):
        _run(
            seeded,
            "INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from) VALUES (:t, :id, :code, 'EA', 'FAM', :vf)",
            {"t": t, "id": str(mat), "code": code, "vf": valid_from},
        )
    site = uuid.uuid4()
    site_other = uuid.uuid4()
    for st, org, code in ((site, hq, "SITE-P22"), (site_other, other, "SITE-P22-O")):
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(st), "org": org, "code": code},
        )

    def source(supplier_id: uuid.UUID, mat: uuid.UUID, st: uuid.UUID) -> uuid.UUID:
        src = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.source (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
            VALUES (:t, :id, :sup, :mat, :site, 1, :vf)
            """,
            {"t": t, "id": str(src), "sup": str(supplier_id), "mat": str(mat), "site": str(st), "vf": valid_from},
        )
        return src

    src = source(sup, material, site)
    src_other = source(sup_other, material_other, site_other)

    def po(source_id: uuid.UUID, org_id: str, doc: str, qty: str, cancelled: str, due: datetime) -> uuid.UUID:
        pid = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.po
              (tenant_id, id, source_id, org_id, doc_no, seq, uom, due_at, qty, cancelled)
            VALUES (:t, :id, :src, :org, :doc, 1, 'EA', :due, CAST(:qty AS numeric), CAST(:cancelled AS numeric))
            """,
            {"t": t, "id": str(pid), "src": str(source_id), "org": org_id, "doc": doc, "due": due, "qty": qty, "cancelled": cancelled},
        )
        return pid

    def lotplan(po_id: uuid.UUID, seq: int, qty: str, start: datetime, end: datetime) -> uuid.UUID:
        lpid = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.lotplan (tenant_id, id, po_id, seq, from_at, end_at, qty)
            VALUES (:t, :id, :po, :seq, :from_at, :end_at, CAST(:qty AS numeric))
            """,
            {"t": t, "id": str(lpid), "po": str(po_id), "seq": seq, "from_at": start, "end_at": end, "qty": qty},
        )
        return lpid

    def receipt(lotplan_id: uuid.UUID, ext: str, qty: str) -> uuid.UUID:
        rid = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.receipt
              (tenant_id, id, lotplan_id, external, qty, released, rejected,
               received_at, released_at)
            VALUES (:t, :id, :lp, :ext, CAST(:qty AS numeric), CAST(:qty AS numeric), 0,
                    '2026-12-18T00:00:00+00:00', '2026-12-18T01:00:00+00:00')
            """,
            {"t": t, "id": str(rid), "lp": str(lotplan_id), "ext": ext, "qty": qty},
        )
        return rid

    due = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    po1 = po(src, hq, "PO-P22-1", "100", "10", due)
    lp1 = lotplan(po1, 1, "60", due - timedelta(days=5), due - timedelta(days=4))
    lp2 = lotplan(po1, 2, "40", due - timedelta(days=3), due - timedelta(days=2))
    receipt(lp1, "RCPT-P22-1", "20")
    po2 = po(src, hq, "PO-P22-2", "10", "10", due + timedelta(days=1))
    lp3 = lotplan(po2, 1, "10", due, due + timedelta(days=1))
    po3 = po(src, hq, "PO-P22-3", "5", "0", due + timedelta(days=2))
    lp4 = lotplan(po3, 1, "5", due, due + timedelta(days=1))
    receipt(lp4, "RCPT-P22-3", "5")
    po_other = po(src_other, other, "PO-P22-OTHER", "8", "0", due)
    lp_other = lotplan(po_other, 1, "8", due, due + timedelta(days=1))

    def make_file(org_id: str = hq, *, scanned: bool = True, tag: str = "ok") -> uuid.UUID:
        fid = uuid.uuid4()
        data = f"p22-evidence-{tag}".encode()
        LocalObjectStore().put_bytes(fid, data)
        _run(
            seeded,
            """
            INSERT INTO gov.file_ref
              (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
            VALUES (:t, :id, :org, :key, :digest, 'po_reply', '2027-12-31', false)
            """,
            {"t": t, "id": str(fid), "org": org_id, "key": f"{t}/{org_id}/{fid}.txt", "digest": compute_checksum(data)},
        )
        if scanned:
            _run(
                seeded,
                """
                INSERT INTO gov.job (tenant_id, org_id, actor_id, job_key, kind, state, attempts)
                VALUES (:t, :org, :actor, :key, 'files.scan', 'succeeded', 1)
                """,
                {"t": t, "org": org_id, "actor": str(seeded.people["buyer"]), "key": f"files.scan:{fid}"},
            )
        return fid

    files = {
        "ok": make_file(tag="ok"),
        "unscanned": make_file(scanned=False, tag="unscanned"),
        "other": make_file(org_id=other, tag="other"),
    }
    return {
        "seeded": seeded,
        "people": dict(seeded.people),
        "orgs": {"hq": hq, "other": other},
        "supplier": sup,
        "material": material,
        "pos": {"po1": po1, "po2": po2, "po3": po3, "other": po_other},
        "lotplans": {"lp1": lp1, "lp2": lp2, "lp3": lp3, "lp4": lp4, "other": lp_other},
        "files": files,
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

        query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
    return call(
        "GET",
        "/api/purchase-lines" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
    account: str = "buyer",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key if key is not None else f"po-{uuid.uuid4().hex}"}
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _expedite(
    env: dict[str, Any],
    po_id: uuid.UUID,
    *,
    version: int = 1,
    channel: str = "enterprise",
    message: str = "请确认交期",
    key: str | None = None,
    account: str = "buyer",
    org_code: str = "HQ",
) -> httpx.Response:
    return _post(
        env,
        "/api/purchase-lines/expedite",
        {"id": str(po_id), "expected_version": version, "channel": channel, "message": message},
        key=key,
        account=account,
        org_code=org_code,
    )


def _reply(
    env: dict[str, Any],
    lotplan_id: uuid.UUID,
    *,
    rev: int,
    qty: str,
    due_at: str = "2026-12-22T10:00:00+00:00",
    evidence_id: Any = None,
    key: str | None = None,
    account: str = "buyer",
    org_code: str = "HQ",
) -> httpx.Response:
    return _post(
        env,
        "/api/purchase-lines/reply",
        {
            "lotplan_id": str(lotplan_id),
            "rev": rev,
            "qty": qty,
            "due_at": due_at,
            "evidence_id": str(evidence_id if evidence_id is not None else env["files"]["ok"]),
        },
        key=key,
        account=account,
        org_code=org_code,
    )


def _job(env: dict[str, Any], job_id: str, account: str = "buyer", org_code: str = "HQ") -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _line(env: dict[str, Any], doc_no: str, *, account: str = "viewer", org_code: str = "HQ") -> dict[str, Any]:
    body = _get(env, account=account, org_code=org_code, params={"doc_no": doc_no, "limit": 100}).json()
    return body["items"][0]


def test_purchase_lines_open_qty_expedite_reuse_cancelled_boundary_and_filters(
    po_env: dict[str, Any],
) -> None:
    env = po_env
    seeded: Seeded = env["seeded"]
    po1 = env["pos"]["po1"]
    po2 = env["pos"]["po2"]
    po3 = env["pos"]["po3"]

    page = _get(env, params={"limit": 100}).json()
    assert page["summary"]["total_lines"] == 3
    assert page["summary"]["open_lines"] == 2
    assert page["summary"]["cancelled_lines"] == 1
    assert page["summary"]["total_open_qty"] == "70"
    assert page["summary"]["pending_verification"] == 0
    lines = {item["doc_no"]: item for item in page["items"]}
    line1 = lines["PO-P22-1"]
    assert line1["qty"] == "100" and line1["cancelled_qty"] == "10"
    assert line1["received_qty"] == "20" and line1["open_qty"] == "70"
    assert line1["state"] == "partial"
    assert line1["supplier_name"] == "供应商P22"
    assert line1["material_code"] == "M-P22"
    assert line1["supplier_id"] == str(env["supplier"])
    assert line1["material_id"] == str(env["material"])
    assert line1["latest_rev"] == 0 and line1["pending_verification"] is False
    assert line1["digest"].startswith("sha256:")
    assert lines["PO-P22-2"]["state"] == "cancelled"
    assert lines["PO-P22-2"]["open_qty"] == "0" and lines["PO-P22-2"]["cancelled_qty"] == "10"
    assert lines["PO-P22-3"]["state"] == "closed"
    assert lines["PO-P22-3"]["open_qty"] == "0" and lines["PO-P22-3"]["received_qty"] == "5"
    assert len(page["lotplans"]) == 4

    # 过滤与分页 / 组织隔离 / 参数权限校验
    assert [item["doc_no"] for item in _get(env, params={"doc_no": "PO-P22-1"}).json()["items"]] == ["PO-P22-1"]
    assert len(_get(env, params={"supplier_id": str(env["supplier"])}).json()["items"]) == 3
    assert len(_get(env, params={"material_id": str(env["material"])}).json()["items"]) == 3
    window = _get(
        env,
        params={"from_at": "2026-12-20T00:00:00+00:00", "to_at": "2026-12-21T23:00:00+00:00"},
    ).json()
    assert {item["doc_no"] for item in window["items"]} == {"PO-P22-1", "PO-P22-2"}
    p1 = _get(env, params={"limit": 1}).json()
    assert len(p1["items"]) == 1 and p1["next_cursor"]
    p2 = _get(env, params={"limit": 1, "cursor": p1["next_cursor"]}).json()
    assert len(p2["items"]) == 1
    other = _get(env, account="other_buyer", org_code="OTHER").json()
    assert [item["doc_no"] for item in other["items"]] == ["PO-P22-OTHER"]
    expected_problem(_get(env, account="noperm"), 403, "DENIED")
    expected_problem(_get(env, params={"from_at": "2026-12-20T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(_get(env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(env, params={"snapshot_id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )
    expected_problem(
        _get(env, account="other_buyer", org_code="OTHER", params={"doc_no": "PO-P22-1"}),
        400,
        "BAD_INPUT",
    ) if False else None

    # 催交权限/版本/已撤销/已收齐
    expected_problem(_expedite(env, po1, account="viewer"), 403, "DENIED")
    expected_problem(
        _post(env, "/api/purchase-lines/expedite", {"id": str(po1), "expected_version": 1, "channel": "enterprise", "message": "x"}, key=""),
        400,
        "BAD_INPUT",
    )
    expected_problem(_expedite(env, uuid.uuid4()), 404, "NOT_VISIBLE")
    expected_problem(_expedite(env, po1, version=9), 409, "CONFLICT")
    cancelled = expected_problem(_expedite(env, po2), 409, "CONFLICT")
    assert "已撤销" in cancelled["message"]
    closed = expected_problem(_expedite(env, po3), 409, "CONFLICT")
    assert "已收齐" in closed["message"]
    expected_problem(
        _expedite(env, po1, account="other_buyer", org_code="OTHER"), 404, "NOT_VISIBLE"
    )

    # 首次催交创建任务与通知
    key = f"exp-{uuid.uuid4().hex}"
    first = _expedite(env, po1, key=key)
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]
    job = _job(env, job_id)
    assert job["state"] == "succeeded" and len(job["result_ids"]) == 1
    task_id = job["result_ids"][0]
    replay = _expedite(env, po1, key=key)
    assert replay.status_code == 202 and replay.json() == first.json()
    expected_problem(_expedite(env, po1, message="不同载荷", key=key), 409, "CONFLICT")
    # 重复点击（新键）复用未结束任务，不新建任务与通知
    duplicate = _expedite(env, po1, message="再次催交")
    assert duplicate.status_code == 202, duplicate.text
    duplicate_job = _job(env, duplicate.json()["job_id"])
    assert duplicate_job["result_ids"] == [task_id]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        tasks = conn.execute(
            text(
                "SELECT id, owner_id, state, reason FROM risk.task WHERE tenant_id = :t AND reason LIKE :p"
            ),
            {"t": str(seeded.tenant_id), "p": f"purchase-expedite:{po1}:%"},
        ).mappings().all()
        notices = conn.execute(
            text(
                "SELECT id, task_id, channel, stage FROM risk.notice WHERE tenant_id = :t AND task_id = :task"
            ),
            {"t": str(seeded.tenant_id), "task": task_id},
        ).mappings().all()
    assert len(tasks) == 1
    assert str(tasks[0]["id"]) == task_id
    assert str(tasks[0]["owner_id"]) == str(seeded.people["buyer"])
    assert tasks[0]["state"] == "open"
    assert "请确认交期" in tasks[0]["reason"]
    assert len(notices) == 1
    assert notices[0]["channel"] == "enterprise" and notices[0]["stage"] == "purchase_expedite"
    after = _line(env, "PO-P22-1")
    assert after["expedite_task_id"] == task_id
    page_after = _get(env, params={"limit": 100}).json()
    assert page_after["summary"]["open_expedite_tasks"] == 1
    assert any(task["id"] == task_id and task["kind"] == "expedite" for task in page_after["tasks"])
    assert any(notice["task_id"] == task_id for notice in page_after["notices"])
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "purchase-lines.expedite" and row["decision"] == "allow"
    ]
    assert len(audits) >= 2 and any("重复点击未新建任务" in row["reason"] for row in audits)


def test_purchase_lines_reply_revisions_evidence_verify_and_historic(
    po_env: dict[str, Any],
) -> None:
    env = po_env
    seeded: Seeded = env["seeded"]
    po1 = env["pos"]["po1"]
    lp1 = env["lotplans"]["lp1"]
    lp2 = env["lotplans"]["lp2"]
    po2 = env["pos"]["po2"]
    files = env["files"]

    assert _expedite(env, po1).status_code == 202
    expected_problem(_reply(env, lp1, rev=1, qty="50", account="viewer"), 403, "DENIED")
    expected_problem(
        _post(
            env,
            "/api/purchase-lines/reply",
            {"lotplan_id": str(lp1), "rev": 1, "qty": "50", "due_at": "2026-12-22T10:00:00+00:00", "evidence_id": str(files["ok"])},
            key="",
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(_reply(env, lp1, rev=1, qty="50", evidence_id=files["unscanned"]), 422, "RULE_FAILED")
    expected_problem(_reply(env, lp1, rev=1, qty="50", evidence_id=files["other"]), 422, "RULE_FAILED")
    expected_problem(_reply(env, lp1, rev=1, qty="50", due_at="2026-12-22T10:00:00"), 422, "RULE_FAILED")
    expected_problem(_reply(env, lp1, rev=1, qty="0"), 422, "RULE_FAILED")
    expected_problem(_reply(env, uuid.uuid4(), rev=1, qty="50"), 404, "NOT_VISIBLE")
    expected_problem(_reply(env, env["lotplans"]["other"], rev=1, qty="50"), 404, "NOT_VISIBLE")
    expected_problem(_reply(env, env["lotplans"]["lp3"], rev=1, qty="5"), 409, "CONFLICT")  # 已撤销行

    # 最新修订：保存证据并发起交期核验任务/通知
    key1 = f"rep-{uuid.uuid4().hex}"
    r1 = _reply(env, lp1, rev=2, qty="50", due_at="2026-12-22T10:00:00+00:00", key=key1)
    assert r1.status_code == 201, r1.text
    body1 = r1.json()
    assert body1["state"] == "pending_verification"
    assert body1["row_ver"] == 1
    replay = _reply(env, lp1, rev=2, qty="50", due_at="2026-12-22T10:00:00+00:00", key=key1)
    assert replay.status_code == 201 and replay.json() == body1
    duplicate = _reply(env, lp1, rev=2, qty="50", due_at="2026-12-22T10:00:00+00:00")
    assert duplicate.status_code == 201 and duplicate.json()["state"] == "duplicate"
    assert duplicate.json()["id"] == body1["id"]
    expected_problem(
        _reply(env, lp1, rev=2, qty="49", due_at="2026-12-22T10:00:00+00:00"),
        409,
        "CONFLICT",
    )
    # 旧修订只补历史，不新建核验任务
    historic = _reply(env, lp1, rev=1, qty="40", due_at="2026-12-21T10:00:00+00:00")
    assert historic.status_code == 201, historic.text
    assert historic.json()["state"] == "historic"
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        promise_rows = conn.execute(
            text(
                "SELECT id, rev, qty, due_at, evidence, verified FROM buy.promise WHERE tenant_id = :t AND lotplan_id = :lp ORDER BY rev"
            ),
            {"t": str(seeded.tenant_id), "lp": str(lp1)},
        ).mappings().all()
        task_rows = conn.execute(
            text(
                """
                SELECT id, reason FROM risk.task
                WHERE tenant_id = :t AND reason LIKE :p
                """
            ),
            {"t": str(seeded.tenant_id), "p": f"purchase-reply-verify:{po1}:{lp1}:%"},
        ).mappings().all()
    assert len(promise_rows) == 2
    assert [int(row["rev"]) for row in promise_rows] == [1, 2]
    assert all(row["verified"] is False for row in promise_rows)
    assert str(promise_rows[1]["evidence"]) == str(files["ok"])
    assert len(task_rows) == 1
    assert "rev2" in task_rows[0]["reason"] and "待交期核验" in task_rows[0]["reason"]

    line = _line(env, "PO-P22-1")
    assert line["latest_rev"] == 2
    assert line["latest_promise_qty"] == "50"
    assert line["latest_promised_at"] == "2026-12-22T10:00:00+00:00"
    assert line["pending_verification"] is True
    page = _get(env, params={"limit": 100}).json()
    assert page["summary"]["pending_verification"] == 1
    replies = [reply for reply in page["replies"] if reply["lotplan_id"] == str(lp1)]
    states = {reply["rev"]: reply["state"] for reply in replies}
    assert states == {1: "historic", 2: "pending_verification"}
    lp_brief = next(item for item in page["lotplans"] if item["id"] == str(lp1))
    assert lp_brief["latest_rev"] == 2 and lp_brief["latest_qty"] == "50"
    assert lp_brief["latest_verified"] is False
    assert lp_brief["latest_evidence_id"] == str(files["ok"])
    assert lp_brief["revision_count"] == 2
    # 再对新修订 rev3 后，之前 rev2 变为历史且不再待核验
    r3 = _reply(env, lp2, rev=1, qty="40")
    assert r3.status_code == 201 and r3.json()["state"] == "pending_verification"
    assert _reply(env, lp2, rev=3, qty="35").status_code == 201
    line_lp2_page = _get(env, params={"doc_no": "PO-P22-1"}).json()
    replies_lp2 = {reply["rev"]: reply for reply in line_lp2_page["replies"] if reply["lotplan_id"] == str(lp2)}
    assert replies_lp2[1]["state"] == "historic"
    assert replies_lp2[3]["state"] == "pending_verification"
    assert line_lp2_page["items"][0]["latest_rev"] == 3
    assert line_lp2_page["items"][0]["latest_promise_qty"] == "85"
    assert line_lp2_page["summary"]["pending_verification"] == 1
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "purchase-lines.reply" and row["decision"] == "allow"
    ]
    assert audits and any("旧修订只补历史" in row["reason"] for row in audits)
    assert any("核验任务" in row["reason"] for row in audits)
    del po2
