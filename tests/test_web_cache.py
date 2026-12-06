"""Web/API 层的核算缓存接线测试（临时 SQLite，自动播种样例）。"""

import io
import threading

from conftest import BAD_CSV, MINIMAL_CSV, OLD_DATUM, SAMPLE_CSV, SAMPLES_DIR, UNIFIED_DATUM  # type: ignore
from app import create_app

QUERY = (
    f"/api/query?old_datum={OLD_DATUM}&target_datum={UNIFIED_DATUM}"
    "&date_from=2000-01-01&date_to=2020-12-31"
)


def test_api_query_reports_group_counts_and_reuses(client):
    first = client.get(QUERY).get_json()
    assert first["groups_computed"] == 7
    assert first["groups_reused"] == 0
    assert first["batch_id"] == first["snapshot"]["id"]

    second = client.get(QUERY).get_json()
    # 同条件再查：每组有效对照都已核算，全部复用
    assert second["groups_computed"] == 0
    assert second["groups_reused"] == 7
    # 结论不受缓存影响
    assert second["segments"][2]["conflicts"][0]["cycle_sum_mm"] == "-980"


def test_switching_target_via_api_reuses_evaluations(client):
    client.get(QUERY)  # 先核算 7 组

    resp = client.get(
        f"/api/query?old_datum={OLD_DATUM}&target_datum=吴淞高程系"
        "&date_from=2000-01-01&date_to=2020-12-31"
    ).get_json()
    assert resp["groups_computed"] == 0
    assert resp["groups_reused"] == 7
    # 不连通目标仍报缺依据（2005 年之前吴淞与旧站无链）
    assert resp["segments"][0]["status"] == "missing"


def test_shorter_range_via_api_reuses_overlapping_groups(client):
    client.get(QUERY)
    resp = client.get(
        f"/api/query?old_datum={OLD_DATUM}&target_datum={UNIFIED_DATUM}"
        "&date_from=2005-01-01&date_to=2010-01-01&end_exclusive=1"
    ).get_json()
    assert resp["groups_computed"] == 0
    assert resp["groups_reused"] == 2


def test_index_page_shows_evaluation_group_chip_and_target_switch(client):
    html = client.get("/").get_data(as_text=True)
    assert "本次实际核算" in html
    assert "复用" in html
    # 目标快切链接保留旧站与日期段
    assert "target_datum=" in html
    assert "吴淞高程系" in html

    # 第二次打开首页：页面上的组数应显示 0 核算、7 复用
    html2 = client.get("/").get_data(as_text=True)
    assert "本次实际核算 <b>0</b> 组 · 复用 <b>7</b> 组" in html2


def test_health_endpoint_exposes_cache_stats(client):
    client.get(QUERY)
    stats = client.get("/api/health").get_json()["evaluation_cache"]
    assert stats["misses"] == 7
    assert stats["entries"] >= 1
    assert stats["max_entries"] >= stats["entries"]
    assert {"hits", "waits", "evictions"} <= set(stats)


def test_reimport_change_then_rollback_reuses_original_evaluation(client):
    # 原始样例查询：核算 7 组
    assert client.get(QUERY).get_json()["groups_computed"] == 7

    # 换成精简样例（内容完全不同）
    minimal = MINIMAL_CSV.read_bytes()
    resp = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(minimal), "comparisons_minimal.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 201

    # 一键换回样例：批次号是新的，但对照内容与最初逐字段相同 -> 原核算复用
    restored = client.post("/api/sample")
    assert restored.status_code == 201
    again = client.get(QUERY).get_json()
    assert again["groups_computed"] == 0
    assert again["groups_reused"] == 7
    assert again["segments"][0]["delta_mm"] == "-300"


def test_failed_import_does_not_poison_cache(client):
    client.get(QUERY)  # 核算 7 组
    bad = BAD_CSV.read_bytes()
    failed = client.post(
        "/api/import",
        data={"csv_file": (io.BytesIO(bad), "comparisons_bad.csv")},
        content_type="multipart/form-data",
    )
    assert failed.status_code == 400
    # 换报失败，现行对照未动：查询继续全部命中缓存
    resp = client.get(QUERY).get_json()
    assert resp["groups_reused"] == 7
    assert resp["groups_computed"] == 0


def test_concurrent_web_queries_evaluate_each_group_once(tmp_path, monkeypatch):
    # Flask test client 的应用上下文是线程局部的，不能跨线程共用；
    # 这里每个线程建独立 app，但共享同一份 SQLite 文件与同一个 EvaluationCache，
    # 与单进程多线程部署下「多请求共享进程内缓存」的真实形态一致。
    import time

    from app import create_app
    from app import datumcore

    # 拉长核算窗口，确保同键的其他请求进入等待而非侥幸串行通过
    original_evaluate = datumcore.evaluate_component

    def slow_evaluate(old_datum, active):
        time.sleep(0.02)
        return original_evaluate(old_datum, active)

    monkeypatch.setattr(datumcore, "evaluate_component", slow_evaluate)

    db_path = tmp_path / "data" / "concurrent.db"
    base_app = create_app(
        {
            "DB_PATH": str(db_path),
            "SAMPLE_CSV": str(SAMPLE_CSV),
            "SAMPLE_DIR": str(SAMPLES_DIR),
            "UNIFIED_DATUM": UNIFIED_DATUM,
            "SECRET_KEY": "test-secret",
        }
    )
    shared_cache = base_app.extensions["evaluation_cache"]

    gate = threading.Event()
    errors: list = []
    payloads: list = []

    def worker():
        app = create_app(
            {
                "DB_PATH": str(db_path),
                "SAMPLE_CSV": str(SAMPLE_CSV),
                "SAMPLE_DIR": str(SAMPLES_DIR),
                "UNIFIED_DATUM": UNIFIED_DATUM,
                "SECRET_KEY": "test-secret",
            }
        )
        # 共享同一个进程内核算缓存
        app.extensions["evaluation_cache"] = shared_cache
        gate.wait()
        try:
            with app.test_client() as client:
                payloads.append(client.get(QUERY).get_json())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join()

    assert not errors
    assert len(payloads) == 6
    stats = shared_cache.stats()
    # 7 个组各只核算一次，6 个并发请求共 42 次取缓存，35 次命中
    assert stats["misses"] == 7
    assert stats["hits"] == 35
    assert stats["waits"] >= 1
    for payload in payloads:
        assert payload["summary"]["total"] == 7
