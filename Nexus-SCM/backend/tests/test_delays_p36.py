"""P36 异常分析测试。

覆盖：到达偏差按 UTC 比较、严格大于阈值（恰好 48 小时不命中）、预测 ETA 标记、
按线路聚类与按主因只统计一次、受影响销售行/采购行、游标分页/筛选/组织隔离、
晚到消息更正重算运段偏差并保存里程碑与运段旧值、幂等与审计。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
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
            "manifest": f"manifest-dl-{snapshot_id.hex[:6]}",
            "archive": f"archive-dl-{snapshot_id.hex[:6]}",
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
def delay_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("viewer", "operator", "noperm", "other_viewer"):
        seeded.create_person(person)
    seeded.grant("viewer", "HQ", "delay_viewer", ["delays.read"], ["*"])
    seeded.grant("operator", "HQ", "delay_operator", ["delays.read", "delays.correct"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_viewer", "OTHER", "other_delay_viewer", ["delays.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'dl-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-dl', 1, 10, 10, 10, 'ready')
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

    def insert_site(org_code: str, code: str) -> uuid.UUID:
        site_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar, lat, lon)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D', 31.3, 120.6)
            """,
            {"t": t, "id": str(site_id), "org": str(seeded.orgs[org_code]), "code": code},
        )
        return site_id

    s1 = insert_site("HQ", "SITE-S1")
    s2 = insert_site("HQ", "SITE-S2")
    s3 = insert_site("HQ", "SITE-S3")
    o1 = insert_site("OTHER", "SITE-O1")
    o2 = insert_site("OTHER", "SITE-O2")

    def utc(day: int, hour: int = 0, minute: int = 0, month: int = 12) -> datetime:
        return datetime(2026, month, day, hour, minute, tzinfo=UTC)

    def insert_material(code: str) -> uuid.UUID:
        material_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, 'EA', 'FAM', :valid)
            """,
            {"t": t, "id": str(material_id), "code": code, "valid": utc(1, month=1)},
        )
        return material_id

    m1 = insert_material("M1")
    m2 = insert_material("M2")
    sales_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.sales (tenant_id, id, org_id, customer, period, order_no)
        VALUES (:t, :id, :org, 'CUST-A', :period, 'SO-P36-01')
        """,
        {"t": t, "id": str(sales_id), "org": hq, "period": date(2026, 12, 1)},
    )

    def insert_line(seq: int, material_id: uuid.UUID, qty: str, due: datetime) -> uuid.UUID:
        line_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO plan.line
              (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty)
            VALUES (:t, :id, :sales, :material, :seq, :due, CAST(:qty AS numeric), CAST(:qty AS numeric))
            """,
            {
                "t": t,
                "id": str(line_id),
                "sales": str(sales_id),
                "material": str(material_id),
                "seq": seq,
                "due": due,
                "qty": qty,
            },
        )
        return line_id

    l1 = insert_line(1, m1, "10", utc(12))
    l2 = insert_line(2, m1, "20", utc(13))
    l3 = insert_line(3, m2, "30", utc(18))
    l4 = insert_line(4, m1, "40", utc(17))
    supplier_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO buy.supplier
          (tenant_id, id, org_id, legal_no, name, state, valid_from)
        VALUES (:t, :id, :org, 'LEGAL-P36', '演示供应商', 'approved', :valid)
        """,
        {"t": t, "id": str(supplier_id), "org": hq, "valid": utc(1, month=1)},
    )

    def insert_source(material_id: uuid.UUID) -> uuid.UUID:
        source_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.source
              (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
            VALUES (:t, :id, :supplier, :material, :site, 1, :valid)
            """,
            {
                "t": t,
                "id": str(source_id),
                "supplier": str(supplier_id),
                "material": str(material_id),
                "site": str(s1),
                "valid": utc(1, month=1),
            },
        )
        return source_id

    src1 = insert_source(m1)
    src2 = insert_source(m2)

    def insert_po(source_id: uuid.UUID, doc_no: str, due: datetime) -> uuid.UUID:
        po_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO buy.po
              (tenant_id, id, source_id, org_id, doc_no, seq, uom, due_at, qty, cancelled)
            VALUES (:t, :id, :source, :org, :doc, 1, 'EA', :due, 100, 10)
            """,
            {
                "t": t,
                "id": str(po_id),
                "source": str(source_id),
                "org": hq,
                "doc": doc_no,
                "due": due,
            },
        )
        return po_id

    po1 = insert_po(src1, "PO-P36-01", utc(12))
    po2 = insert_po(src2, "PO-P36-02", utc(18))

    def insert_leg(
        key: str,
        ref_no: str,
        carrier: str,
        origin_id: uuid.UUID,
        target_id: uuid.UUID,
        *,
        planned: datetime,
        eta: datetime | None = None,
        actual: datetime | None = None,
        cargo_lines: list[uuid.UUID] | None = None,
        milestones: list[tuple[int, str, datetime]] | None = None,
    ) -> dict[str, uuid.UUID | str]:
        shipment_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
            VALUES (:t, :id, :ref, 'ROAD', :carrier)
            """,
            {"t": t, "id": str(shipment_id), "ref": ref_no, "carrier": carrier},
        )
        leg_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO logi.leg
              (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta, actual_at)
            VALUES (:t, :id, :ship, :origin, :target, 1, :planned, :eta, :actual)
            """,
            {
                "t": t,
                "id": str(leg_id),
                "ship": str(shipment_id),
                "origin": str(origin_id),
                "target": str(target_id),
                "planned": planned,
                "eta": eta,
                "actual": actual,
            },
        )
        for idx, line_id in enumerate(cargo_lines or [], start=1):
            _run(
                seeded,
                """
                INSERT INTO logi.cargo
                  (tenant_id, id, shipment_id, line_id, box, seq, qty, uom)
                VALUES (:t, :id, :ship, :line, :box, :seq, 1, 'EA')
                """,
                {
                    "t": t,
                    "id": str(uuid.uuid4()),
                    "ship": str(shipment_id),
                    "line": str(line_id),
                    "box": f"BOX-{key}-{idx}",
                    "seq": idx,
                },
            )
        for seq, location, at in milestones or []:
            _run(
                seeded,
                """
                INSERT INTO logi.milestone
                  (tenant_id, id, leg_id, seq, location, occurred_at, received_at, zone)
                VALUES (:t, :id, :leg, :seq, :loc, :at, :at, 'Asia/Shanghai')
                """,
                {
                    "t": t,
                    "id": str(uuid.uuid4()),
                    "leg": str(leg_id),
                    "seq": seq,
                    "loc": location,
                    "at": at,
                },
            )
        return {"leg_id": leg_id, "shipment_id": shipment_id, "ref": ref_no}

    leg_a = insert_leg(
        "A", "SHP-P36-A", "CARRER-A", s1, s2,
        planned=utc(10), eta=utc(11), actual=utc(12), cargo_lines=[l1],
    )
    leg_b = insert_leg(
        "B", "SHP-P36-B", "CARRER-B", s1, s2,
        planned=utc(11), eta=utc(12), actual=utc(13, 12), cargo_lines=[l2],
        milestones=[(1, "SITE-S2", utc(13, 12))],
    )
    leg_c = insert_leg(
        "C", "SHP-P36-C", "CARRER-C", s2, s3,
        planned=utc(15), eta=utc(18), actual=None, cargo_lines=[l3],
    )
    leg_d = insert_leg(
        "D", "SHP-P36-D", "CARRER-D", s2, s1,
        planned=utc(16), eta=utc(17), actual=utc(17, 12), cargo_lines=[l4],
    )
    leg_e = insert_leg(
        "E", "SHP-P36-E", "CARRER-E", s1, s3,
        planned=utc(18), eta=utc(17), actual=utc(17, 19), cargo_lines=[],
    )
    leg_f = insert_leg(
        "F", "SHP-P36-F", "CARRER-F", s2, s3,
        planned=utc(19), eta=utc(20, 6), actual=utc(21), cargo_lines=[],
    )
    leg_g = insert_leg(
        "G", "SHP-OT-G", "CARRER-O", o1, o2,
        planned=utc(10), eta=utc(11), actual=utc(12), cargo_lines=[],
    )

    def insert_risk(key: str, level: int, fingerprint: str, org_id: str = hq) -> uuid.UUID:
        risk_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
            VALUES (:t, :id, :org, :owner, :fp, :level, :detected, 'open')
            """,
            {
                "t": t,
                "id": str(risk_id),
                "org": org_id,
                "owner": str(seeded.people["operator"]),
                "fp": fingerprint,
                "level": level,
                "detected": utc(9),
            },
        )
        return risk_id

    risk_port = insert_risk("port", 3, "港口拥堵")
    risk_weather = insert_risk("weather", 4, "极端天气")

    def insert_impact(
        risk_id: uuid.UUID,
        line_id: uuid.UUID,
        path_key: str,
        from_at: datetime,
        end_at: datetime,
        snapshot: uuid.UUID = sealed_snapshot,
    ) -> None:
        _run(
            seeded,
            """
            INSERT INTO risk.impact
              (tenant_id, id, risk_id, line_id, snapshot_id, path_key, qty, from_at, end_at)
            VALUES (:t, :id, :risk, :line, :snap, :path, 5, :from_at, :end_at)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "risk": str(risk_id),
                "line": str(line_id),
                "snap": str(snapshot),
                "path": path_key,
                "from_at": from_at,
                "end_at": end_at,
            },
        )

    # 路径键按运段、运单与线路分别匹配；B 同时关联两条风险，主因取等级更高者一次
    insert_impact(
        risk_port, l1, f"leg:{leg_a['leg_id']}", utc(10), utc(12)
    )
    insert_impact(
        risk_port, l2, f"leg:{leg_b['leg_id']}", utc(11), utc(13, 12)
    )
    insert_impact(
        risk_weather, l2, f"shipment:{leg_b['shipment_id']}", utc(11), utc(13, 12)
    )
    insert_impact(
        risk_port, l3, f"{s2}:{s3}", utc(15), utc(18)
    )

    def make_file(
        org_id: str = hq, *, scanned: bool = True, classification: str = "delay_evidence"
    ) -> uuid.UUID:
        file_id = uuid.uuid4()
        data = b"late-message-evidence"
        LocalObjectStore().put_bytes(file_id, data)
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
                "key": f"{t}/{org_id}/{file_id}.txt",
                "digest": compute_checksum(data),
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

    evidence_ok = make_file()
    evidence_unscanned = make_file(scanned=False)
    evidence_other = make_file(other)

    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "sites": {"s1": s1, "s2": s2, "s3": s3, "o1": o1},
        "lines": {"l1": l1, "l2": l2, "l3": l3, "l4": l4},
        "pos": {"po1": po1, "po2": po2},
        "legs": {"a": leg_a, "b": leg_b, "c": leg_c, "d": leg_d, "e": leg_e, "f": leg_f, "g": leg_g},
        "evidence": {"ok": evidence_ok, "unscanned": evidence_unscanned, "other": evidence_other},
        "tx": t,
        "hq": hq,
        "other": other,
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
        "/api/delays" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _correct(
    env: dict[str, Any],
    *,
    leg_id: uuid.UUID,
    seq: int,
    occurred_at: str,
    location: str,
    evidence_id: uuid.UUID,
    key: str | None = None,
    account: str = "operator",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key} if key is not None else {}
    return call(
        "POST",
        "/api/delays/correct",
        token=seeded.token(account, org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        headers=headers,
        json_body={
            "leg_id": str(leg_id),
            "seq": seq,
            "occurred_at": occurred_at,
            "location": location,
            "evidence_id": str(evidence_id),
        },
    )


def test_delays_threshold_boundary_prediction_primary_cause_and_downstream(
    delay_env: dict[str, Any],
) -> None:
    legs = delay_env["legs"]
    lines = delay_env["lines"]
    pos = delay_env["pos"]

    # 默认阈值 48 小时严格大于：恰好 48h 的 A 不命中；30h 的 F 也不命中
    resp = _get(
        delay_env,
        params={"snapshot_id": str(delay_env["sealed_snapshot"]), "threshold_hours": "48"},
    )
    assert resp.status_code == 200, resp.text
    page = resp.json()
    assert page["snapshot_id"] == str(delay_env["sealed_snapshot"])
    assert page["as_of"] == "2026-12-20T12:00:00+00:00"
    assert [item["leg_id"] for item in page["items"]] == [
        str(legs["c"]["leg_id"]),
        str(legs["b"]["leg_id"]),
    ]
    c = page["items"][0]
    assert c["delay_hours"] == "72"
    assert c["deviation_hours"] == "72"
    assert c["predicted"] is True
    assert c["arrival_basis"] == "eta_predicted"
    assert "actual_at" not in c
    assert c["arrival_at"] == "2026-12-18T00:00:00+00:00"
    assert c["planned_at"] == "2026-12-15T00:00:00+00:00"
    assert c["cause"] == "港口拥堵"
    assert c["risk_id"]
    assert c["line_ids"] == [str(lines["l3"])]
    assert c["affected_lines"][0]["order_no"] == "SO-P36-01"
    assert c["affected_lines"][0]["material_id"]
    assert [p["po_id"] for p in c["purchase_lines"]] == [str(pos["po2"])]
    assert c["ref_no"] == "SHP-P36-C"
    assert c["digest"].startswith("sha256:")

    b = page["items"][1]
    assert b["delay_hours"] == "60"
    assert b["predicted"] is False
    assert b["arrival_basis"] == "actual"
    assert b["actual_at"] == "2026-12-13T12:00:00+00:00"
    assert b["cause"] == "极端天气"  # 同时关联港口拥堵(3)与极端天气(4)，主因只取一条
    assert b["line_ids"] == [str(lines["l2"])]
    assert [p["po_id"] for p in b["purchase_lines"]] == [str(pos["po1"])]
    assert b["origin_code"] == "SITE-S1" and b["target_code"] == "SITE-S2"

    summary = page["summary"]
    assert summary["threshold_hours"] == "48"
    assert summary["comparator"] == ">"
    assert summary["total_delays"] == 2
    assert summary["total_delay_hours"] == "132"
    causes = {entry["cause"]: entry for entry in summary["cause_clusters"]}
    assert causes["港口拥堵"]["leg_count"] == 1
    assert causes["港口拥堵"]["total_delay_hours"] == "72"
    assert causes["极端天气"]["leg_count"] == 1
    assert causes["极端天气"]["total_delay_hours"] == "60"
    assert sum(entry["leg_count"] for entry in summary["cause_clusters"]) == summary["total_delays"]
    routes = {entry["route_key"]: entry for entry in summary["route_clusters"]}
    r23 = next(v for v in routes.values() if v["origin_code"] == "SITE-S2" and v["target_code"] == "SITE-S3")
    assert r23["leg_count"] == 1 and r23["waybill_count"] == 1
    assert r23["total_delay_hours"] == "72"
    assert {line["line_id"] for line in summary["affected_lines"]} == {str(lines["l2"]), str(lines["l3"])}
    assert {po["po_id"] for po in summary["purchase_lines"]} == {str(pos["po1"]), str(pos["po2"])}
    assert "严格大于" in summary["note"] and "UTC" in summary["note"]

    # 阈值降到 47：A 的 48h 纳入；同一线路 S1->S2 两票延误聚合，但主因分别归并一次
    page47 = _get(
        delay_env,
        params={"snapshot_id": str(delay_env["sealed_snapshot"]), "threshold_hours": "47"},
    ).json()
    assert [item["leg_id"] for item in page47["items"]] == [
        str(legs["c"]["leg_id"]),
        str(legs["b"]["leg_id"]),
        str(legs["a"]["leg_id"]),
    ]
    a = page47["items"][2]
    assert a["delay_hours"] == "48"
    assert a["cause"] == "港口拥堵"
    assert a["line_ids"] == [str(lines["l1"])]
    assert a["affected_lines"][0]["line_id"] == str(lines["l1"])
    assert [p["po_id"] for p in a["purchase_lines"]] == [str(pos["po1"])]
    routes47 = {entry["route_key"]: entry for entry in page47["summary"]["route_clusters"]}
    r12 = next(v for v in routes47.values() if v["origin_code"] == "SITE-S1" and v["target_code"] == "SITE-S2")
    assert r12["leg_count"] == 2 and r12["waybill_count"] == 2
    assert r12["total_delay_hours"] == "108"
    assert r12["avg_delay_hours"] == "54"
    causes47 = {entry["cause"]: entry for entry in page47["summary"]["cause_clusters"]}
    assert causes47["港口拥堵"]["leg_count"] == 2
    assert causes47["港口拥堵"]["total_delay_hours"] == "120"
    assert causes47["极端天气"]["leg_count"] == 1
    assert page47["summary"]["total_delays"] == 3

    # 阈值 24：包含预测 30h 的 F（快照截点后实际到达不采信，ETA 预测且标记预测）
    page24 = _get(
        delay_env,
        params={"snapshot_id": str(delay_env["sealed_snapshot"]), "threshold_hours": "24"},
    ).json()
    by_leg = {item["leg_id"]: item for item in page24["items"]}
    assert set(by_leg) == {
        str(legs["a"]["leg_id"]),
        str(legs["b"]["leg_id"]),
        str(legs["c"]["leg_id"]),
        str(legs["d"]["leg_id"]),
        str(legs["f"]["leg_id"]),
    }
    f = by_leg[str(legs["f"]["leg_id"])]
    assert f["delay_hours"] == "30"
    assert f["predicted"] is True
    assert f["arrival_basis"] == "eta_predicted"
    assert f["arrival_at"] == "2026-12-20T06:00:00+00:00"
    assert "actual_at" not in f
    assert f["cause"] == "未关联风险主因"
    assert f["line_ids"] == []
    # 提前到达的 E 延误差为负、延误为 0，阈值 0 严格大于不命中
    page0 = _get(
        delay_env,
        params={"snapshot_id": str(delay_env["sealed_snapshot"]), "threshold_hours": "0"},
    ).json()
    assert str(legs["e"]["leg_id"]) not in {item["leg_id"] for item in page0["items"]}
    assert "48" in {item["delay_hours"] for item in page0["items"]}


def test_delays_filters_pagination_org_permissions_and_validation(
    delay_env: dict[str, Any],
) -> None:
    seeded: Seeded = delay_env["seeded"]
    legs = delay_env["legs"]
    sites = delay_env["sites"]
    snapshot = str(delay_env["sealed_snapshot"])

    # 线路过滤：经过 S1 的运段
    by_route = _get(
        delay_env,
        params={
            "snapshot_id": snapshot,
            "threshold_hours": "24",
            "route_id": str(sites["s1"]),
        },
    ).json()
    assert {item["leg_id"] for item in by_route["items"]} == {
        str(legs["a"]["leg_id"]),
        str(legs["b"]["leg_id"]),
        str(legs["d"]["leg_id"]),
    }

    # 时间窗按锁定计划过滤
    window = _get(
        delay_env,
        params={
            "snapshot_id": snapshot,
            "threshold_hours": "24",
            "from_at": "2026-12-11T00:00:00+00:00",
            "to_at": "2026-12-12T00:00:00+00:00",
        },
    ).json()
    assert [item["leg_id"] for item in window["items"]] == [str(legs["b"]["leg_id"])]

    # 单运段 id 查询与不存在
    single = _get(
        delay_env,
        params={"snapshot_id": snapshot, "threshold_hours": "47", "id": str(legs["a"]["leg_id"])},
    ).json()
    assert [item["leg_id"] for item in single["items"]] == [str(legs["a"]["leg_id"])]
    expected_problem(
        _get(delay_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE"
    )

    # 游标分页稳定，汇总不随分页变化
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {
            "snapshot_id": snapshot,
            "threshold_hours": "24",
            "limit": 2,
        }
        if cursor:
            params["cursor"] = cursor
        page = _get(delay_env, params=params).json()
        collected.extend(item["leg_id"] for item in page["items"])
        assert page["summary"]["total_delays"] == 5
        assert page["summary"]["total_delay_hours"] == "246"
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [
        str(legs["c"]["leg_id"]),
        str(legs["b"]["leg_id"]),
        str(legs["a"]["leg_id"]),
        str(legs["d"]["leg_id"]),
        str(legs["f"]["leg_id"]),
    ]

    # 组织隔离：其他组织只看自组织运段
    other = _get(
        delay_env,
        account="other_viewer",
        org_code="OTHER",
        params={"snapshot_id": str(delay_env["other_snapshot"]), "threshold_hours": "47"},
    ).json()
    assert [item["leg_id"] for item in other["items"]] == [str(legs["g"]["leg_id"])]
    assert other["items"][0]["delay_hours"] == "48"
    assert other["summary"]["total_delays"] == 1

    # 权限与校验
    expected_problem(_get(delay_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get(delay_env, params={"snapshot_id": str(delay_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(delay_env, params={"snapshot_id": str(delay_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(delay_env, params={"threshold_hours": "-1"}), 400, "BAD_INPUT")
    expected_problem(_get(delay_env, params={"threshold_hours": "1.1234567"}), 400, "BAD_INPUT")
    expected_problem(_get(delay_env, params={"threshold_hours": "abc"}), 400, "BAD_INPUT")
    expected_problem(_get(delay_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(delay_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            delay_env,
            params={"from_at": "2026-12-02T00:00:00+00:00", "to_at": "2026-12-01T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )
    del seeded


def test_delays_correct_recomputes_saves_old_values_and_is_idempotent(
    delay_env: dict[str, Any],
) -> None:
    seeded: Seeded = delay_env["seeded"]
    legs = delay_env["legs"]
    evidence = delay_env["evidence"]
    leg_b = legs["b"]["leg_id"]

    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=1,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="SITE-S2",
            evidence_id=evidence["ok"],
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=1,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="SITE-S2",
            evidence_id=evidence["ok"],
            key="viewer-key-0001",
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=1,
            occurred_at="2026-12-13T06:00:00",
            location="SITE-S2",
            evidence_id=evidence["ok"],
            key="naive-time-0001",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=1,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="   ",
            evidence_id=evidence["ok"],
            key="blank-location-0001",
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=2,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="SITE-S2",
            evidence_id=evidence["unscanned"],
            key="unscanned-evidence-1",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=2,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="SITE-S2",
            evidence_id=evidence["other"],
            key="other-evidence-0001",
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _correct(
            delay_env,
            leg_id=legs["g"]["leg_id"],
            seq=1,
            occurred_at="2026-12-13T06:00:00+00:00",
            location="SITE-O2",
            evidence_id=evidence["ok"],
            key="other-leg-0000001",
        ),
        404,
        "NOT_VISIBLE",
    )

    # 正确更正既有到达里程碑：保存里程碑旧值，运段实际到达从 13日12:00 重算为 06:00
    key = f"correct-{uuid.uuid4().hex}"
    corrected = _correct(
        delay_env,
        leg_id=leg_b,
        seq=1,
        occurred_at="2026-12-13T06:00:00+00:00",
        location="SITE-S2",
        evidence_id=evidence["ok"],
        key=key,
    )
    assert corrected.status_code == 201, corrected.text
    body = corrected.json()
    assert body["state"] == "corrected"
    assert body["row_ver"] == 2
    milestone_id = body["id"]

    row = seeded.engine.connect()
    try:
        with seeded.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(seeded.tenant_id)},
            )
            ms = conn.execute(
                text(
                    """
                    SELECT location, occurred_at, corrected_at, prev_location,
                           prev_occurred_at, prev_received_at, evidence_id
                    FROM logi.milestone WHERE tenant_id = :t AND id = :id
                    """
                ),
                {"t": str(seeded.tenant_id), "id": milestone_id},
            ).mappings().one()
            leg_row = conn.execute(
                text(
                    """
                    SELECT actual_at, prev_actual_at, delay_corrected_at
                    FROM logi.leg WHERE tenant_id = :t AND id = :id
                    """
                ),
                {"t": str(seeded.tenant_id), "id": str(leg_b)},
            ).mappings().one()
    finally:
        row.close()
    assert ms["location"] == "SITE-S2"
    assert ms["occurred_at"] == datetime(2026, 12, 13, 6, 0, tzinfo=UTC)
    assert ms["prev_location"] == "SITE-S2"
    assert ms["prev_occurred_at"] == datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert ms["prev_received_at"] == datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert ms["corrected_at"] is not None
    assert str(ms["evidence_id"]) == str(evidence["ok"])
    assert leg_row["actual_at"] == datetime(2026, 12, 13, 6, 0, tzinfo=UTC)
    assert leg_row["prev_actual_at"] == datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    assert leg_row["delay_corrected_at"] is not None

    # 偏差重算：60h -> 54h；GET /delays 与审计一致
    page = _get(
        delay_env,
        params={
            "snapshot_id": str(delay_env["sealed_snapshot"]),
            "threshold_hours": "47",
            "id": str(leg_b),
        },
    ).json()
    assert page["items"][0]["delay_hours"] == "54"
    assert page["items"][0]["actual_at"] == "2026-12-13T06:00:00+00:00"
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "delays.correct" and row["decision"] == "allow"
    ]
    assert audits and "60h → 54h" in audits[-1]["reason"]
    assert "第1条里程碑" in audits[-1]["reason"]

    # 幂等回放同键返回原结果；同键异载荷 409
    replay = _correct(
        delay_env,
        leg_id=leg_b,
        seq=1,
        occurred_at="2026-12-13T06:00:00+00:00",
        location="SITE-S2",
        evidence_id=evidence["ok"],
        key=key,
    )
    assert replay.status_code == 201
    assert replay.json() == body
    expected_problem(
        _correct(
            delay_env,
            leg_id=leg_b,
            seq=1,
            occurred_at="2026-12-13T07:00:00+00:00",
            location="SITE-S2",
            evidence_id=evidence["ok"],
            key=key,
        ),
        409,
        "CONFLICT",
    )

    # 再将里程碑纠正为非到达位置：清除由该到达里程碑计算的实际到达，保存旧值
    moved = _correct(
        delay_env,
        leg_id=leg_b,
        seq=1,
        occurred_at="2026-12-13T06:00:00+00:00",
        location="IN_TRANSIT-HUB",
        evidence_id=evidence["ok"],
        key=f"move-{uuid.uuid4().hex}",
    )
    assert moved.status_code == 201, moved.text
    assert moved.json()["row_ver"] == 3
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        leg_after = conn.execute(
            text("SELECT actual_at, prev_actual_at FROM logi.leg WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(leg_b)},
        ).mappings().one()
    assert leg_after["actual_at"] is None
    assert leg_after["prev_actual_at"] == datetime(2026, 12, 13, 6, 0, tzinfo=UTC)
    # 回退为按 ETA（12日00:00）预测：延迟 24h，不再命中严格大于 24
    page_after = _get(
        delay_env,
        params={
            "snapshot_id": str(delay_env["sealed_snapshot"]),
            "threshold_hours": "23",
            "id": str(leg_b),
        },
    ).json()
    assert page_after["items"][0]["delay_hours"] == "24"
    assert page_after["items"][0]["predicted"] is True
    assert page_after["items"][0]["arrival_basis"] == "eta_predicted"
    assert Decimal(page_after["items"][0]["delay_hours"]) == Decimal("24")
    del legs
