"""Flask 页面与 JSON API 测试（使用临时 SQLite，自动播种样例）。"""

import io
import json

from conftest import BAD_CSV, MINIMAL_CSV, OLD_DATUM, UNIFIED_DATUM


def test_health_and_seeded_sample(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["comparison_count"] == 7

    comp = client.get("/api/comparisons").get_json()
    assert comp["count"] == 7
    assert comp["snapshot"]["id"] is not None
    assert len(comp["comparisons"]) == 7

    datums = client.get("/api/datums").get_json()["datums"]
    assert UNIFIED_DATUM in datums
    assert OLD_DATUM in datums


def test_index_page_renders_full_scenario(client):
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert OLD_DATUM in html
    assert UNIFIED_DATUM in html
    # 三种结论中文标签都应出现在首屏（默认条件自动查询）
    assert "可换算" in html
    assert "冲突" in html
    assert "缺依据" in html
    # 冲突环闭合差与矛盾对照 ID
    assert "-980" in html
    assert "第 3 段" in html


def test_api_query_default_scenario(client):
    resp = client.get(
        f"/api/query?old_datum={OLD_DATUM}&target_datum={UNIFIED_DATUM}"
        "&date_from=2000-01-01&date_to=2020-12-31"
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["summary"] == {"total": 7, "convertible": 4, "missing": 2, "conflict": 1}
    segs = data["segments"]
    assert segs[0]["delta_mm"] == "-300"
    assert segs[1]["delta_mm"] == "-320"
    assert segs[2]["status"] == "conflict"
    assert segs[2]["conflicts"][0]["cycle_sum_mm"] == "-980"
    assert segs[2]["basis_ids"] == [2, 3, 4]
    assert segs[3]["delta_mm"] == "+660"
    assert segs[4]["status"] == "missing"
    assert segs[5]["delta_mm"] == "-260"
    assert segs[6]["status"] == "missing"
    # 快照批次被带回
    assert data["snapshot"]["row_count"] == 7


def test_api_query_post_json_and_exclusive_end(client):
    payload = {
        "old_datum": OLD_DATUM,
        "target_datum": UNIFIED_DATUM,
        "date_from": "2005-01-01",
        "date_to": "2010-01-01",
        "end_exclusive": True,
    }
    resp = client.post("/api/query", json=payload)
    assert resp.status_code == 200
    segs = resp.get_json()["segments"]
    assert [(s["start"], s["status"]) for s in segs] == [
        ("2005-01-01", "conflict"),
        ("2006-01-01", "convertible"),
    ]


def test_api_query_bad_params_400(client):
    resp = client.get("/api/query?old_datum=X&target_datum=U&date_from=not-a-date&date_to=2020-01-01")
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False

    resp2 = client.get("/api/query?old_datum=&target_datum=U&date_from=2020-01-01&date_to=2021-01-01")
    assert resp2.status_code == 400


def test_failed_import_keeps_old_snapshot_queryable(client):
    bad = BAD_CSV.read_bytes()
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(bad), "comparisons_bad.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["ok"] is False
    assert body["errors"], "应返回逐行错误"

    # 旧表仍是 7 条样例，查询照旧
    assert client.get("/api/comparisons").get_json()["count"] == 7
    q = client.get(
        f"/api/query?old_datum={OLD_DATUM}&target_datum={UNIFIED_DATUM}"
        "&date_from=2000-01-01&date_to=2020-12-31"
    ).get_json()
    assert q["summary"]["total"] == 7
    assert q["summary"]["conflict"] == 1

    # 失败批次有审计记录
    batches = client.get("/api/batches").get_json()["batches"]
    assert any(b["status"] == "failed" for b in batches)


def test_successful_replace_swaps_whole_table(client):
    minimal = MINIMAL_CSV.read_bytes()
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(minimal), "comparisons_minimal.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["ok"] is True
    assert body["row_count"] == 2

    comp = client.get("/api/comparisons").get_json()
    assert comp["count"] == 2
    assert comp["snapshot"]["id"] == body["batch_id"]

    # 旧样例基准名已随整表替换消失
    datums = client.get("/api/datums").get_json()["datums"]
    assert OLD_DATUM not in datums
    assert "青湾站旧基面" in datums

    # 新表上的查询：青湾 -> 统一，经京津中转，反向累加 -160-40 = -200
    q = client.get(
        "/api/query?old_datum=青湾站旧基面&target_datum=1985国家高程基准"
        "&date_from=2015-01-01&date_to=2025-12-31"
    ).get_json()
    assert q["summary"]["total"] == 1
    seg = q["segments"][0]
    assert seg["status"] == "convertible"
    assert seg["delta_mm"] == "-200"
    assert seg["basis_ids"] == [2, 1]  # BFS 先经 #2 到京津，再经 #1 到统一


def test_paste_text_import_and_sample_endpoint(client):
    csv_text = "基准1,基准2,毫米差,生效起,生效止\nA,B,+7,2020-01-01,2021-01-01\n"
    resp = client.post("/api/import", json={"csv_text": csv_text, "filename": "paste.csv"})
    assert resp.status_code == 201
    assert resp.get_json()["row_count"] == 1

    # 一键样例换报恢复 7 条
    resp2 = client.post("/api/sample")
    assert resp2.status_code == 201
    assert resp2.get_json()["row_count"] == 7


def test_html_pages_and_export_and_sample_download(client):
    assert client.get("/import").status_code == 200
    assert client.get("/records").status_code == 200
    assert client.get("/export.csv").status_code == 200
    exported = client.get("/export.csv").get_data(as_text=True)
    assert "基准1,基准2,毫米差" in exported

    dl = client.get("/samples/comparisons_sample.csv")
    assert dl.status_code == 200
    assert "老港站冻结基面" in dl.get_data(as_text=True)

    # 路径穿越被拦
    assert client.get("/samples/..%2f..%2fapp%2f__init__.py").status_code in (400, 404)


def test_form_import_failure_renders_errors_without_change(client):
    bad = BAD_CSV.read_text(encoding="utf-8")
    resp = client.post("/import", data={"csv_text": bad, "source_name": "手工粘贴坏表"})
    assert resp.status_code == 400
    html = resp.get_data(as_text=True)
    assert "CSV 校验未通过" in html
    assert "2019-01-01" in html  # 倒置日期出现在错误信息中
    assert client.get("/api/comparisons").get_json()["count"] == 7

    # 表单成功换报 -> 303 跳转 records
    good = MINIMAL_CSV.read_text(encoding="utf-8")
    resp2 = client.post("/import", data={"csv_text": good}, follow_redirects=False)
    assert resp2.status_code == 303
    assert "/records?replaced=" in resp2.headers["Location"]
