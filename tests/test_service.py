"""End-to-end tests for the weighted-yield comparison service.

Run with:  .venv/bin/pytest -q
Each test gets an isolated temp SQLite database.
"""

from __future__ import annotations

import json

import pytest

from app import create_app, services
from app.db import connect, init_db
from app.services import ValidationError


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    return path


@pytest.fixture()
def conn(db_path):
    c = connect(db_path)
    yield c
    c.close()


BASELINE = "2026-01"

BASE_RECORDS = [
    # 基准月：权重 M1=200(A only) M2=200(120+80) M3=330(150+180)
    # M4=100 M5=90，合计 920
    {"line_code": "A", "month": BASELINE, "model": "M1", "inspected": 200, "qualified": 190},
    {"line_code": "A", "month": BASELINE, "model": "M2", "inspected": 120, "qualified": 114},
    {"line_code": "A", "month": BASELINE, "model": "M3", "inspected": 150, "qualified": 138},
    {"line_code": "B", "month": BASELINE, "model": "M2", "inspected": 80, "qualified": 72},
    {"line_code": "B", "month": BASELINE, "model": "M3", "inspected": 180, "qualified": 171},
    {"line_code": "B", "month": BASELINE, "model": "M4", "inspected": 100, "qualified": 95},
    {"line_code": "B", "month": BASELINE, "model": "M5", "inspected": 90, "qualified": 81},
]


def seed_baseline(conn):
    return services.publish(conn, BASE_RECORDS, baseline_month=BASELINE, note="baseline")


# --------------------------------------------------------------------------
# 1. 基准权重 = 两线基准月合计检验数
# --------------------------------------------------------------------------

def test_baseline_weights_are_sum_of_both_lines(conn):
    seed_baseline(conn)
    res = services.compute_all(conn, BASELINE)[BASELINE]
    weights = {d["model"]: d["baseline_weight"] for d in res["details"] if d["line_code"] == "A"}
    assert weights == {"M1": 200, "M2": 200, "M3": 330, "M4": 100, "M5": 90}
    assert res["baseline_total"] == 920


def test_baseline_month_itself_excludes_single_line_models(conn):
    """基准月自身也按同一规则比较：M1（仅A）、M4/M5（仅B）必须排除。"""
    seed_baseline(conn)
    data = services.get_published_month(conn, BASELINE)
    h = data["header"]
    # 入选 M2(200)+M3(330)=530 / 920
    assert h["covered_weight"] == 530
    assert h["baseline_total"] == 920
    assert h["comparable"] == 1
    assert h["coverage"] == pytest.approx(530 / 920)

    included = {d["model"] for d in data["details"] if d["included"] and d["line_code"] == "A"}
    assert included == {"M2", "M3"}
    excluded = {d["model"]: d["exclude_reason"]
                for d in data["details"] if not d["included"] and d["line_code"] == "A"}
    assert set(excluded) == {"M1", "M4", "M5"}
    assert "无该型号报送" in excluded["M1"]


# --------------------------------------------------------------------------
# 2. 归一化权重两线一致 + 手算加权良率
# --------------------------------------------------------------------------

def test_weighted_yield_matches_hand_calculation(conn):
    seed_baseline(conn)
    records = [
        {"line_code": "A", "month": "2026-03", "model": "M2", "inspected": 60, "qualified": 57},
        {"line_code": "A", "month": "2026-03", "model": "M3", "inspected": 100, "qualified": 88},
        {"line_code": "B", "month": "2026-03", "model": "M2", "inspected": 50, "qualified": 46},
        {"line_code": "B", "month": "2026-03", "model": "M3", "inspected": 140, "qualified": 133},
    ]
    services.publish(conn, records, note="march")
    data = services.get_published_month(conn, "2026-03")
    h = data["header"]
    assert h["comparable"] == 1
    assert h["coverage"] == pytest.approx(530 / 920)

    # 归一化权重：M2 = 200/530，M3 = 330/530，两线完全相同
    norm = {(d["model"], d["line_code"]): d["norm_weight"] for d in data["details"] if d["included"]}
    assert norm[("M2", "A")] == pytest.approx(200 / 530)
    assert norm[("M2", "B")] == pytest.approx(200 / 530)
    assert norm[("M3", "A")] == pytest.approx(330 / 530)
    assert abs(norm[("M2", "A")] + norm[("M3", "A")] - 1.0) < 1e-12

    yields = {r["line_code"]: r["weighted_yield"] for r in data["lines"]}
    p2, p3 = 200 / 530, 330 / 530
    assert yields["A"] == pytest.approx(p2 * (57 / 60) + p3 * (88 / 100))
    assert yields["B"] == pytest.approx(p2 * (46 / 50) + p3 * (133 / 140))


def test_partial_coverage_single_common_model(conn):
    seed_baseline(conn)
    records = [
        {"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 110, "qualified": 104},
        {"line_code": "A", "month": "2026-02", "model": "M3", "inspected": 90, "qualified": 81},
        {"line_code": "B", "month": "2026-02", "model": "M3", "inspected": 130, "qualified": 122},
        {"line_code": "B", "month": "2026-02", "model": "M4", "inspected": 70, "qualified": 66},
    ]
    services.publish(conn, records, note="feb")
    h = services.get_published_month(conn, "2026-02")["header"]
    # 只有 M3 共同有检验；覆盖 = 330/920
    assert h["covered_weight"] == 330
    assert h["coverage"] == pytest.approx(330 / 920)
    assert h["comparable"] == 1
    # 单一入选型号 => 归一化权重 1，加权良率 = 型号良率
    data = services.get_published_month(conn, "2026-02")
    yields = {r["line_code"]: r["weighted_yield"] for r in data["lines"]}
    assert yields["A"] == pytest.approx(81 / 90)
    assert yields["B"] == pytest.approx(122 / 130)


# --------------------------------------------------------------------------
# 3. 零覆盖 => 无法比较
# --------------------------------------------------------------------------

def test_zero_coverage_when_lines_share_no_model(conn):
    seed_baseline(conn)
    records = [
        {"line_code": "A", "month": "2026-04", "model": "M1", "inspected": 80, "qualified": 76},
        {"line_code": "B", "month": "2026-04", "model": "M4", "inspected": 40, "qualified": 38},
    ]
    services.publish(conn, records, note="april")
    data = services.get_published_month(conn, "2026-04")
    h = data["header"]
    assert h["comparable"] == 0
    assert h["covered_weight"] == 0
    assert h["coverage"] == 0.0
    assert all(r["weighted_yield"] is None for r in data["lines"])


def test_zero_weight_models_never_included(conn):
    """当月共同型号在基准月没有检验（权重 0），仍判定无法比较。"""
    seed_baseline(conn)
    records = [
        {"line_code": "A", "month": "2026-05", "model": "M9", "inspected": 10, "qualified": 9},
        {"line_code": "B", "month": "2026-05", "model": "M9", "inspected": 20, "qualified": 18},
    ]
    services.publish(conn, records, note="may-new-model")
    data = services.get_published_month(conn, "2026-05")
    assert data["header"]["comparable"] == 0
    detail = [d for d in data["details"] if d["model"] == "M9" and d["line_code"] == "A"][0]
    assert detail["included"] == 0
    assert "权重为 0" in detail["exclude_reason"]


def test_zero_inspected_treated_as_no_valid_inspection(conn):
    seed_baseline(conn)
    records = [
        {"line_code": "A", "month": "2026-06", "model": "M3", "inspected": 0, "qualified": 0},
        {"line_code": "B", "month": "2026-06", "model": "M3", "inspected": 50, "qualified": 49},
    ]
    services.publish(conn, records, note="june")
    data = services.get_published_month(conn, "2026-06")
    assert data["header"]["comparable"] == 0
    detail = [d for d in data["details"] if d["model"] == "M3" and d["line_code"] == "A"][0]
    assert detail["included"] == 0
    assert "检验数为 0" in detail["exclude_reason"]


# --------------------------------------------------------------------------
# 4. 批量更正：upsert 语义
# --------------------------------------------------------------------------

def test_batch_correction_upserts_existing_report(conn):
    seed_baseline(conn)
    before = conn.execute(
        "SELECT qualified FROM reports WHERE line_code='A' AND month=? AND model='M1'",
        (BASELINE,),
    ).fetchone()["qualified"]
    assert before == 190

    vid = services.publish(
        conn,
        [{"line_code": "A", "month": BASELINE, "model": "M1", "inspected": 200, "qualified": 198}],
        note="correction",
    )
    after = conn.execute(
        "SELECT qualified FROM reports WHERE line_code='A' AND month=? AND model='M1'",
        (BASELINE,),
    ).fetchone()["qualified"]
    assert after == 198
    # 同主键只有一行
    cnt = conn.execute(
        "SELECT COUNT(*) c FROM reports WHERE line_code='A' AND month=? AND model='M1'",
        (BASELINE,),
    ).fetchone()["c"]
    assert cnt == 1
    assert services.current_version_id(conn) == vid


# --------------------------------------------------------------------------
# 5. 失败回滚：数据与结果都沿用原版
# --------------------------------------------------------------------------

def test_invalid_publish_rolls_back_everything(conn):
    v1 = seed_baseline(conn)
    before_count = conn.execute("SELECT COUNT(*) c FROM reports").fetchone()["c"]

    good = {"line_code": "A", "month": "2026-07", "model": "M3", "inspected": 10, "qualified": 9}
    bad = {"line_code": "B", "month": "2026-07", "model": "M3", "inspected": 10, "qualified": 12}
    with pytest.raises(ValidationError):
        services.publish(conn, [good, bad], note="should fail")

    # 原始报数无变化（连“好记录”也不能留下）
    assert conn.execute("SELECT COUNT(*) c FROM reports").fetchone()["c"] == before_count
    assert conn.execute(
        "SELECT COUNT(*) c FROM reports WHERE month='2026-07'"
    ).fetchone()["c"] == 0
    # 没有新版本，当前版本仍是 v1
    assert services.current_version_id(conn) == v1
    assert conn.execute("SELECT COUNT(*) c FROM result_versions").fetchone()["c"] == 1


def test_invalid_payload_variants(conn):
    seed_baseline(conn)
    bad_payloads = [
        [{"line_code": "C", "month": "2026-02", "model": "M1", "inspected": 1, "qualified": 1}],
        [{"line_code": "A", "month": "2026/02", "model": "M1", "inspected": 1, "qualified": 1}],
        [{"line_code": "A", "month": "2026-02", "model": "M1", "inspected": -1, "qualified": 0}],
        [{"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 5, "qualified": 6}],
        [{"line_code": "A", "month": "2026-02", "model": "", "inspected": 5, "qualified": 6}],
        [{"line_code": "A", "month": "2026-02", "inspected": 5, "qualified": 6}],
    ]
    for payload in bad_payloads:
        with pytest.raises(ValidationError):
            services.validate_records(payload)
    # 批次内重复主键
    dup = [
        {"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 5, "qualified": 4},
        {"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 7, "qualified": 6},
    ]
    with pytest.raises(ValidationError):
        services.validate_records(dup)


def test_publish_without_baseline_rejected(conn):
    with pytest.raises(ValidationError):
        services.publish(
            conn,
            [{"line_code": "A", "month": "2026-02", "model": "M1", "inspected": 5, "qualified": 4}],
        )
    assert services.current_version_id(conn) is None


# --------------------------------------------------------------------------
# 6. 基准月换报 -> 权重变化传播到所有已发布月份
# --------------------------------------------------------------------------

def test_baseline_correction_propagates_to_all_months(conn):
    seed_baseline(conn)
    services.publish(conn, [
        {"line_code": "A", "month": "2026-03", "model": "M2", "inspected": 60, "qualified": 57},
        {"line_code": "A", "month": "2026-03", "model": "M3", "inspected": 100, "qualified": 88},
        {"line_code": "B", "month": "2026-03", "model": "M2", "inspected": 50, "qualified": 46},
        {"line_code": "B", "month": "2026-03", "model": "M3", "inspected": 140, "qualified": 133},
    ], note="march v1")

    old = services.get_published_month(conn, "2026-03")
    old_yield_a = [r["weighted_yield"] for r in old["lines"] if r["line_code"] == "A"][0]
    assert old["header"]["coverage"] == pytest.approx(530 / 920)

    # 更正基准月：A 线 M3 检验数 150 -> 300（权重 330 -> 480，总量 920 -> 1070）
    v3 = services.publish(conn, [
        {"line_code": "A", "month": BASELINE, "model": "M3", "inspected": 300, "qualified": 280},
    ], note="baseline correction")

    new = services.get_published_month(conn, "2026-03")
    h = new["header"]
    assert h["version_id"] == v3
    assert h["baseline_total"] == 1070
    assert h["covered_weight"] == 680  # M2=200 + M3=480
    assert h["coverage"] == pytest.approx(680 / 1070)

    yields = {r["line_code"]: r["weighted_yield"] for r in new["lines"]}
    p2, p3 = 200 / 680, 480 / 680
    assert yields["A"] == pytest.approx(p2 * (57 / 60) + p3 * (88 / 100))
    assert yields["A"] != old_yield_a

    # 历史版本仍可按 version_id 查询，数值保持旧版
    old_again = services.get_published_month(conn, "2026-03", version_id=2)
    assert old_again["header"]["baseline_total"] == 920
    old_line_a = [r for r in old_again["lines"] if r["line_code"] == "A"][0]
    assert old_line_a["weighted_yield"] == pytest.approx(old_yield_a)


def test_changing_baseline_month_reweights_everything(conn):
    seed_baseline(conn)
    # 把 2026-03 的数据先报上，并将其设为新基准月
    march = [
        {"line_code": "A", "month": "2026-03", "model": "M3", "inspected": 100, "qualified": 88},
        {"line_code": "B", "month": "2026-03", "model": "M3", "inspected": 140, "qualified": 133},
    ]
    vid = services.publish(conn, march, baseline_month="2026-03", note="new baseline")
    assert services.get_baseline_month(conn) == "2026-03"
    rows = {r["month"]: r for r in services.list_published_months(conn)}
    # 新基准月：只有 M3 有权重（240），2026-01 两线共同型号 M2/M3 在 03 月只有 M3 有权重
    jan = rows["2026-01"]
    assert jan["baseline_total"] == 240
    assert jan["covered_weight"] == 240
    assert jan["comparable"] == 1
    versions = services.list_versions(conn)
    assert versions[0]["version_id"] == vid and versions[0]["is_current"] == 1


# --------------------------------------------------------------------------
# 7. 版本与查询语义
# --------------------------------------------------------------------------

def test_queries_read_published_tables_only(conn):
    """没有发布时查询为空；写入但未发布的数据不可通过结果接口看到。"""
    assert services.list_published_months(conn) == []
    # 直接写原始报数但不发布
    from app.db import write_transaction
    with write_transaction(conn):
        services.upsert_reports(conn, BASE_RECORDS[:1])
    assert services.list_published_months(conn) == []
    assert services.current_version_id(conn) is None


def test_old_version_remains_visible_during_recalc(conn, monkeypatch):
    v1 = seed_baseline(conn)
    # 模拟重算进行中（新事务未提交）：查询必须仍返回 v1
    from app.db import write_transaction as real_tx
    held = conn.execute("SELECT version_id FROM current_version").fetchone()
    assert held["version_id"] == v1
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert services.current_version_id(conn) == v1
        assert services.list_published_months(conn)[0]["version_id"] == v1
    finally:
        conn.execute("ROLLBACK")


# --------------------------------------------------------------------------
# 8. Flask API / 页面
# --------------------------------------------------------------------------

@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setenv("YIELD_DB_PATH", str(db_path))
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _seed_via_api(client):
    resp = client.post("/api/publish", json={
        "baseline_month": BASELINE, "note": "seed", "records": BASE_RECORDS,
    })
    assert resp.status_code == 201
    return resp.get_json()["version_id"]


def test_api_health_and_empty_state(client):
    assert client.get("/api/health").get_json() == {"status": "ok"}
    body = client.get("/api/results").get_json()
    assert body["current_version_id"] is None and body["results"] == []
    assert client.get("/").status_code == 200


def test_api_publish_and_results_flow(client):
    vid = _seed_via_api(client)
    body = client.get("/api/results").get_json()
    assert body["current_version_id"] == vid
    jan = next(r for r in body["results"] if r["month"] == BASELINE)
    assert jan["comparable"] == 1
    assert jan["coverage"] == pytest.approx(530 / 920)

    detail = client.get(f"/api/results/{BASELINE}").get_json()
    assert detail["header"]["version_id"] == vid
    assert len(detail["details"]) == 10  # 5 models × 2 lines

    versions = client.get("/api/versions").get_json()["versions"]
    assert len(versions) == 1 and versions[0]["is_current"] == 1


def test_api_failed_publish_keeps_old_version(client):
    v1 = _seed_via_api(client)
    resp = client.post("/api/publish", json={
        "records": [
            {"line_code": "A", "month": "2026-09", "model": "M3", "inspected": 10, "qualified": 9},
            {"line_code": "B", "month": "2026-09", "model": "M3", "inspected": 10, "qualified": 99},
        ],
        "note": "bad",
    })
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["rolled_back"] is True
    assert body["current_version_id"] == v1
    assert client.get("/api/results").get_json()["current_version_id"] == v1
    # 报数页也看不到失败批次的数据
    reports = client.get("/api/reports?month=2026-09").get_json()["reports"]
    assert reports == []


def test_api_zero_coverage_month_marked_uncomparable(client):
    _seed_via_api(client)
    client.post("/api/publish", json={"records": [
        {"line_code": "A", "month": "2026-04", "model": "M1", "inspected": 80, "qualified": 76},
        {"line_code": "B", "month": "2026-04", "model": "M4", "inspected": 40, "qualified": 38},
    ]})
    row = next(r for r in client.get("/api/results").get_json()["results"] if r["month"] == "2026-04")
    assert row["comparable"] == 0
    assert row["coverage"] == 0.0
    assert row["yield_a"] is None and row["yield_b"] is None
    page = client.get("/months/2026-04")
    assert page.status_code == 200
    assert "无法比较".encode() in page.data


def test_form_publish_and_flash(client):
    resp = client.post("/publish", data={
        "baseline_month": BASELINE,
        "note": "form seed",
        "records": json.dumps(BASE_RECORDS),
    }, follow_redirects=True)
    assert resp.status_code == 200
    assert "发布成功".encode() in resp.data

    # 非法 JSON
    resp = client.post("/publish", data={"records": "{not json"}, follow_redirects=True)
    assert "不是合法 JSON".encode() in resp.data

    # 校验失败 -> 错误闪现且仍只有一个版本
    resp = client.post("/publish", data={
        "records": json.dumps([
            {"line_code": "A", "month": "2026-09", "model": "M3", "inspected": 1, "qualified": 2},
        ]),
    }, follow_redirects=True)
    assert "发布失败，已回滚".encode() in resp.data
    assert len(client.get("/api/versions").get_json()["versions"]) == 1


def test_404_and_reports_page(client):
    _seed_via_api(client)
    assert client.get("/months/1999-01").status_code == 404
    assert client.get("/api/results/1999-01").status_code == 404
    page = client.get("/reports")
    assert page.status_code == 200 and "检验报数".encode() in page.data
