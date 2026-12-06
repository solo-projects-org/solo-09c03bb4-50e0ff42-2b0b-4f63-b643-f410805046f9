"""分量核算缓存（EvaluationCache）与 plan_query 缓存接线的测试。

覆盖需求：同批/同旧站/有效对照相同只核算一次；换目标、缩短日期范围、
并发查询均复用；换报后内容不同自动分键，换报退回内容相同的原表可复用；
目标不连通时仍报缺依据（即使旧站分量内有冲突）；LRU 淘汰与异常传播。
"""

import threading
from datetime import date
from decimal import Decimal

import pytest

from app.datumcore import (
    STATUS_CONFLICT,
    STATUS_CONVERTIBLE,
    STATUS_MISSING,
    Comparison,
    EvaluationCache,
    evaluate_component,
    plan_query,
    resolve_query_dates,
)
from conftest import OLD_DATUM, SAMPLE_CSV, UNIFIED_DATUM  # type: ignore
from app.csvio import decode_csv_bytes, parse_csv_text


def _q(records, old=OLD_DATUM, target=UNIFIED_DATUM,
       date_from="2000-01-01", date_to="2020-12-31", cache=None, batch_id=None):
    qs, qe = resolve_query_dates(
        date.fromisoformat(date_from), date.fromisoformat(date_to), True
    )
    return plan_query(records, old, target, qs, qe, cache=cache, batch_id=batch_id)


def _sample_comparisons():
    parsed = parse_csv_text(decode_csv_bytes(SAMPLE_CSV.read_bytes()))
    assert parsed.ok
    return [
        Comparison(
            id=i + 1,
            datum_a=r.datum_a,
            datum_b=r.datum_b,
            delta_mm=r.delta_mm,
            valid_from=r.valid_from,
            valid_to=r.valid_to,
            source="comparisons_sample.csv",
        )
        for i, r in enumerate(parsed.rows)
    ]


# ---------- 基本复用：首次全核算，后续全复用，结论不变 ----------

def test_first_query_computes_all_groups_second_reuses(sample_comparisons):
    cache = EvaluationCache()
    plan1 = _q(sample_comparisons, cache=cache, batch_id=1)
    assert plan1.groups_computed == 7
    assert plan1.groups_reused == 0
    assert cache.stats()["misses"] == 7

    plan2 = _q(sample_comparisons, cache=cache, batch_id=1)
    assert plan2.groups_computed == 0
    assert plan2.groups_reused == 7
    stats = cache.stats()
    assert stats["hits"] == 7
    assert stats["misses"] == 7

    # 复用路径与现场核算结论逐项一致
    fresh = _q(sample_comparisons)
    assert [(s.status, s.delta_mm) for s in plan2.segments] == [
        (s.status, s.delta_mm) for s in fresh.segments
    ]
    # 冲突环证据同样被复用（非空且闭合差一致）
    assert plan2.segments[2].conflicts[0].cycle_sum_mm == Decimal("-980")


def test_shorter_date_range_reuses_overlapping_groups(sample_comparisons):
    cache = EvaluationCache()
    _q(sample_comparisons, cache=cache, batch_id=1)  # 先核算全区间 7 组

    # 缩短到 [2005-01-01, 2010-01-01)（exclusive）：冲突段 + 链路段，两组都已核算
    qs = date(2005, 1, 1)
    qe = date(2010, 1, 1)
    plan = plan_query(
        sample_comparisons, OLD_DATUM, UNIFIED_DATUM, qs, qe,
        cache=cache, batch_id=1,
    )
    assert plan.groups_computed == 0
    assert plan.groups_reused == 2
    assert [s.status for s in plan.segments] == [STATUS_CONFLICT, STATUS_CONVERTIBLE]


# ---------- 换目标：分量核算与目标无关，只按目标出结论 ----------

def test_switching_target_reuses_same_component_evaluation(sample_comparisons):
    cache = EvaluationCache()
    plan_u = _q(sample_comparisons, target=UNIFIED_DATUM, cache=cache, batch_id=1)
    computed_after_first = cache.stats()["misses"]
    assert computed_after_first == 7

    # 换查吴淞高程系：旧站相同、每组有效对照相同 -> 全部复用，零新核算
    plan_w = _q(sample_comparisons, target="吴淞高程系", cache=cache, batch_id=1)
    assert plan_w.groups_computed == 0
    assert plan_w.groups_reused == 7
    assert cache.stats()["misses"] == computed_after_first

    # 吴淞在 2005 年起与旧站连通：前两段缺依据，之后可换算 +470
    assert plan_w.segments[0].status == STATUS_MISSING
    assert plan_w.segments[1].status == STATUS_MISSING
    wusong_seg = next(s for s in plan_w.segments if s.start == date(2006, 1, 1))
    assert wusong_seg.status == STATUS_CONVERTIBLE
    assert wusong_seg.delta_mm == Decimal("470")


def test_disconnected_target_reports_missing_even_when_component_conflicted():
    # 旧站 X 的分量内自带矛盾环（X-A-U 三角不闭合），目标 Z 只与孤立基准 W 相连
    rows = [
        Comparison(1, "X", "U", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(2, "X", "A", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(3, "A", "U", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(4, "W", "Z", Decimal("50"), date(2020, 1, 1), date(2030, 1, 1)),
    ]
    cache = EvaluationCache()

    # 先查连通目标 U：分量内冲突
    conflict_plan = _q(
        rows, old="X", target="U",
        date_from="2020-01-01", date_to="2029-12-31",
        cache=cache, batch_id=1,
    )
    assert conflict_plan.segments[0].status == STATUS_CONFLICT

    # 同一分量核算复用到不连通目标 Z：必须报缺依据，而不是冲突
    missing_plan = _q(
        rows, old="X", target="Z",
        date_from="2020-01-01", date_to="2029-12-31",
        cache=cache, batch_id=1,
    )
    seg = missing_plan.segments[0]
    assert seg.status == STATUS_MISSING
    assert seg.delta_mm is None
    assert seg.conflicts == []
    assert missing_plan.groups_computed == 0
    assert missing_plan.groups_reused == 1


# ---------- 并发：同键只核算一次，等待者复用同一结果 ----------

def test_concurrent_identical_queries_evaluate_once(sample_comparisons, monkeypatch):
    import time

    cache = EvaluationCache()
    start_gate = threading.Event()
    calls = {"n": 0}
    calls_lock = threading.Lock()
    original = evaluate_component

    def concurrent_evaluate(old_datum, active):
        # 拉长核算窗口，确保同键的其他线程进入等待而不是侥幸串行通过
        time.sleep(0.02)
        with calls_lock:
            calls["n"] += 1
        return original(old_datum, active)

    monkeypatch.setattr("app.datumcore.evaluate_component", concurrent_evaluate)

    results: list = []
    errors: list = []

    def worker():
        start_gate.wait()  # 8 个线程同时开跑
        try:
            results.append(_q(sample_comparisons, cache=cache, batch_id=1))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    start_gate.set()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == 8
    # 7 个原子时段各只核算一次；8 个并发请求共 56 次取缓存，49 次命中
    assert calls["n"] == 7
    stats = cache.stats()
    assert stats["misses"] == 7
    assert stats["hits"] == 49
    assert stats["waits"] >= 1
    for plan in results:
        assert plan.summary()["total"] == 7
        assert plan.segments[2].status == STATUS_CONFLICT


def test_failed_evaluation_propagates_and_waiter_retries(monkeypatch):
    cache = EvaluationCache()
    rows = [
        Comparison(1, "X", "U", Decimal("10"), date(2020, 1, 1), date(2030, 1, 1)),
    ]
    gate = threading.Event()
    fail_next = {"flag": True}

    def flaky_evaluate(old_datum, active):
        gate.wait()
        if fail_next["flag"]:
            fail_next["flag"] = False
            raise RuntimeError("boom")
        return evaluate_component(old_datum, active)

    monkeypatch.setattr("app.datumcore.evaluate_component", flaky_evaluate)

    outcomes: list = []

    def worker():
        gate.set()  # 让两个线程同时进入核算函数
        try:
            evaluation, reused = cache.get_or_evaluate("X", rows)
            outcomes.append(("ok", reused))
        except RuntimeError:
            outcomes.append(("err", None))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    statuses = sorted(o[0] for o in outcomes)
    assert statuses == ["err", "ok"]  # 一个收到异常，另一个重试成功
    # 重试成功者之后，缓存已可用：再来一次直接命中
    _evaluation, reused = cache.get_or_evaluate("X", rows)
    assert reused is True


# ---------- 换报：内容不同自动分键；退回内容相同的表可复用 ----------

def test_reimport_with_different_content_uses_new_evaluation(sample_comparisons):
    cache = EvaluationCache()
    _q(sample_comparisons, cache=cache, batch_id=1)
    assert cache.stats()["misses"] == 7

    # 换报：改一条差值，id 与区间不变但内容变了 -> 签名不同，必须重新核算
    changed = [
        Comparison(
            id=r.id, datum_a=r.datum_a, datum_b=r.datum_b,
            delta_mm=(r.delta_mm + Decimal("5")) if r.id == 1 else r.delta_mm,
            valid_from=r.valid_from, valid_to=r.valid_to, source=r.source,
        )
        for r in sample_comparisons
    ]
    plan_new = _q(changed, cache=cache, batch_id=2)
    # 只有含 #1 的第一组签名变化需重新核算，其余 6 组有效对照未变、全部复用
    assert plan_new.groups_computed == 1
    assert plan_new.groups_reused == 6
    # 第 1 段换算值随新对照变化（-305 而非 -300）
    assert plan_new.segments[0].delta_mm == Decimal("-305")
    # 未改动的分段结论不变
    assert plan_new.segments[1].delta_mm == Decimal("-320")


def test_reimport_rollback_to_identical_content_reuses_evaluation():
    records = _sample_comparisons()
    cache = EvaluationCache()
    plan1 = _q(records, cache=cache, batch_id=1)
    assert plan1.groups_computed == 7

    # 换报退回：逐字段相同的对照表，但批次号是新的（整表替换会重开批次）
    restored = [
        Comparison(
            id=r.id, datum_a=r.datum_a, datum_b=r.datum_b, delta_mm=r.delta_mm,
            valid_from=r.valid_from, valid_to=r.valid_to, source=r.source,
        )
        for r in records
    ]
    plan2 = _q(restored, cache=cache, batch_id=99)
    assert plan2.groups_computed == 0
    assert plan2.groups_reused == 7
    assert [(s.status, s.delta_mm) for s in plan2.segments] == [
        (s.status, s.delta_mm) for s in plan1.segments
    ]


def test_different_old_datum_never_shares_evaluation(sample_comparisons):
    cache = EvaluationCache()
    _q(sample_comparisons, old=OLD_DATUM, cache=cache, batch_id=1)
    # 西闸站假定基面是另一个连通分量的根：键不同，全部重新核算
    plan = _q(sample_comparisons, old="西闸站假定基面", target=UNIFIED_DATUM,
              cache=cache, batch_id=1)
    assert plan.groups_computed == 7
    assert plan.groups_reused == 0


# ---------- LRU 淘汰与边界 ----------

def test_lru_eviction_respects_max_entries():
    cache = EvaluationCache(max_entries=2)

    def row(rid: int) -> Comparison:
        return Comparison(
            id=rid, datum_a="X", datum_b=f"U{rid}", delta_mm=Decimal(rid),
            valid_from=date(2020, 1, 1), valid_to=date(2030, 1, 1),
        )

    cache.get_or_evaluate("X", [row(1)])
    cache.get_or_evaluate("X", [row(2)])
    assert cache.stats()["entries"] == 2
    cache.get_or_evaluate("X", [row(3)])  # 挤掉最久未用的 #1，留下 #2、#3
    stats = cache.stats()
    assert stats["entries"] == 2
    assert stats["evictions"] == 1

    # #1 已被淘汰，再次访问是新核算（并把最久未用的 #2 挤掉）
    _e, reused_one = cache.get_or_evaluate("X", [row(1)])
    assert reused_one is False
    assert cache.stats()["evictions"] == 2
    # #3 仍在缓存内可命中
    _e, reused_three = cache.get_or_evaluate("X", [row(3)])
    assert reused_three is True
    assert cache.stats()["hits"] >= 1


def test_cache_without_cache_argument_keeps_legacy_behavior(sample_comparisons):
    plan = _q(sample_comparisons)  # 不传 cache
    assert plan.groups_computed == 7
    assert plan.groups_reused == 0
    assert plan.batch_id is None
    assert plan.to_dict()["groups_computed"] == 7


def test_empty_active_set_is_cacheable_and_missing():
    cache = EvaluationCache()
    qs, qe = date(2020, 1, 1), date(2021, 1, 1)
    plan1 = plan_query([], "X", "U", qs, qe, cache=cache, batch_id=1)
    assert plan1.segments[0].status == STATUS_MISSING
    assert plan1.groups_computed == 1
    plan2 = plan_query([], "X", "U", qs, qe, cache=cache, batch_id=1)
    assert plan2.groups_reused == 1
    assert plan2.segments[0].status == STATUS_MISSING


def test_invalid_max_entries_rejected():
    with pytest.raises(ValueError):
        EvaluationCache(max_entries=0)
