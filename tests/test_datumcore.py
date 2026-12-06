"""核心分段/换算/冲突逻辑测试，场景与 samples/comparisons_sample.csv 对齐。"""

from datetime import date
from decimal import Decimal

from app.datumcore import (
    STATUS_CONFLICT,
    STATUS_CONVERTIBLE,
    STATUS_MISSING,
    Comparison,
    mm_text,
    plan_query,
    resolve_query_dates,
)
from conftest import OLD_DATUM, UNIFIED_DATUM  # type: ignore


def _query(records, old=OLD_DATUM, target=UNIFIED_DATUM,
           date_from="2000-01-01", date_to="2020-12-31", inclusive=True):
    qs, qe = resolve_query_dates(
        date.fromisoformat(date_from),
        date.fromisoformat(date_to),
        inclusive,
    )
    return plan_query(records, old, target, qs, qe)


def test_sample_default_query_has_seven_segments(sample_comparisons):
    plan = _query(sample_comparisons)
    assert len(plan.segments) == 7
    assert plan.summary() == {
        "total": 7,
        STATUS_CONVERTIBLE: 4,
        STATUS_CONFLICT: 1,
        STATUS_MISSING: 2,
    }


def test_segment_ranges_are_half_open_boundaries(sample_comparisons):
    plan = _query(sample_comparisons)
    ranges = [(s.start.isoformat(), s.end.isoformat()) for s in plan.segments]
    assert ranges == [
        ("2000-01-01", "2003-01-01"),
        ("2003-01-01", "2005-01-01"),
        ("2005-01-01", "2006-01-01"),
        ("2006-01-01", "2010-01-01"),
        ("2010-01-01", "2014-01-01"),
        ("2014-01-01", "2018-01-01"),
        ("2018-01-01", "2021-01-01"),  # 2020-12-31 含当日 -> 内部止点 2021-01-01
    ]


def test_convertible_segments_values_and_reverse_negation(sample_comparisons):
    segs = _query(sample_comparisons).segments

    # 第 1 段：R1 以 (统一, 旧) +300 登记，旧->统一必须反向取反 = -300
    assert segs[0].status == STATUS_CONVERTIBLE
    assert segs[0].delta_mm == Decimal("-300")
    assert [s.comparison_id for s in segs[0].path] == [1]
    assert segs[0].path[0].signed_mm == Decimal("-300")
    assert mm_text(segs[0].delta_mm) == "-300"

    # 第 2 段：R2 +320 反向 -> -320
    assert segs[1].status == STATUS_CONVERTIBLE
    assert segs[1].delta_mm == Decimal("-320")
    assert [s.comparison_id for s in segs[1].path] == [2]

    # 第 4 段：R3 旧->吴淞 +470（正向），R4 以 (统一,吴淞) -190 登记，
    # 吴淞->统一为反向 +190；合计 +660
    assert segs[3].status == STATUS_CONVERTIBLE
    assert segs[3].delta_mm == Decimal("660")
    assert [s.comparison_id for s in segs[3].path] == [3, 4]
    assert [s.signed_mm for s in segs[3].path] == [Decimal("470"), Decimal("190")]
    assert mm_text(segs[3].delta_mm) == "+660"

    # 第 6 段：R6 直接以 (旧,统一) -260 登记，同向使用
    assert segs[5].status == STATUS_CONVERTIBLE
    assert segs[5].delta_mm == Decimal("-260")
    assert [s.comparison_id for s in segs[5].path] == [6]


def test_conflict_segment_lists_proving_cycle(sample_comparisons):
    segs = _query(sample_comparisons).segments
    conflict = segs[2]
    assert conflict.start.isoformat() == "2005-01-01"
    assert conflict.end.isoformat() == "2006-01-01"
    assert conflict.status == STATUS_CONFLICT
    assert conflict.delta_mm is None
    assert len(conflict.conflicts) == 1

    group = conflict.conflicts[0]
    cycle_ids = sorted(s.comparison_id for s in group.cycle)
    # 矛盾三角由 R2（直接）、R3、R4（中转链）构成
    assert cycle_ids == [2, 3, 4]
    # 环闭合差 = X->U(-320) + U->吴淞(-190) + 吴淞->X(-470) = -980 != 0
    assert group.cycle_sum_mm == Decimal("-980")
    assert group.cycle_sum_mm != 0
    # 两条竞争路径给出不同合计，证据齐全
    totals = sorted(r.total_mm for r in group.routes)
    assert totals == [Decimal("-510"), Decimal("470")]
    for route in group.routes:
        assert route.steps and all(s.comparison_id for s in route.steps)


def test_missing_segments_for_disconnected_and_branch_only(sample_comparisons):
    segs = _query(sample_comparisons).segments

    # 第 5 段只有西闸站记录（R5），与旧站不在同一连通分量
    assert segs[4].status == STATUS_MISSING
    assert segs[4].active_ids == [5]
    assert segs[4].delta_mm is None
    assert "缺" in segs[4].note

    # 第 7 段旧站只连到珠江基准（R7），到不了统一基准
    assert segs[6].status == STATUS_MISSING
    assert segs[6].active_ids == [7]


def test_exclusive_end_boundary_omits_tail(sample_comparisons):
    # 显式 half-open：[2005-01-01, 2010-01-01) 只有冲突段与链路段
    plan = _query(
        sample_comparisons,
        date_from="2005-01-01",
        date_to="2010-01-01",
        inclusive=False,
    )
    assert [(s.start.isoformat(), s.end.isoformat(), s.status) for s in plan.segments] == [
        ("2005-01-01", "2006-01-01", STATUS_CONFLICT),
        ("2006-01-01", "2010-01-01", STATUS_CONVERTIBLE),
    ]


def test_single_direct_row_reverse_negation_both_directions():
    row = Comparison(
        id=1, datum_a="U", datum_b="X", delta_mm=Decimal("320"),
        valid_from=date(2020, 1, 1), valid_to=date(2030, 1, 1),
    )
    to_unified = plan_query([row], "X", "U", date(2020, 1, 1), date(2021, 1, 1))
    assert to_unified.segments[0].status == STATUS_CONVERTIBLE
    assert to_unified.segments[0].delta_mm == Decimal("-320")

    to_old = plan_query([row], "U", "X", date(2020, 1, 1), date(2021, 1, 1))
    assert to_old.segments[0].delta_mm == Decimal("320")


def test_consistent_alternative_paths_agree():
    # 两条独立路径 X->A->U 与 X->B->U 合计相同 -> 可换算
    rows = [
        Comparison(1, "X", "A", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(2, "A", "U", Decimal("200"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(3, "X", "B", Decimal("50"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(4, "B", "U", Decimal("250"), date(2020, 1, 1), date(2030, 1, 1)),
    ]
    plan = plan_query(rows, "X", "U", date(2020, 1, 1), date(2021, 1, 1))
    seg = plan.segments[0]
    assert seg.status == STATUS_CONVERTIBLE
    assert seg.delta_mm == Decimal("300")


def test_inconsistent_parallel_paths_flag_conflict():
    rows = [
        Comparison(1, "X", "U", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(2, "X", "A", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
        Comparison(3, "A", "U", Decimal("100"), date(2020, 1, 1), date(2030, 1, 1)),
    ]
    plan = plan_query(rows, "X", "U", date(2020, 1, 1), date(2021, 1, 1))
    seg = plan.segments[0]
    assert seg.status == STATUS_CONFLICT
    assert seg.delta_mm is None
    ids = sorted(s.comparison_id for c in seg.conflicts for s in c.cycle)
    assert ids == [1, 2, 3]


def test_no_edges_at_all_is_missing():
    plan = plan_query([], "X", "U", date(2020, 1, 1), date(2021, 1, 1))
    assert len(plan.segments) == 1
    assert plan.segments[0].status == STATUS_MISSING


def test_same_datum_query_is_zero_without_edges():
    plan = plan_query([], "U", "U", date(2020, 1, 1), date(2021, 1, 1))
    seg = plan.segments[0]
    assert seg.status == STATUS_CONVERTIBLE
    assert seg.delta_mm == Decimal("0")
    assert seg.path == []


def test_invalid_date_range_raises():
    try:
        plan_query([], "X", "U", date(2021, 1, 1), date(2020, 1, 1))
        assert False, "应当抛出 ValueError"
    except ValueError:
        pass


def test_boundary_split_uses_all_intervals_not_daily():
    # 跨越 3 年、边界只有两个：不应逐日展开
    rows = [
        Comparison(1, "X", "U", Decimal("1"), date(2000, 1, 1), date(2003, 1, 1)),
        Comparison(2, "X", "U", Decimal("2"), date(2003, 1, 1), date(2005, 1, 1)),
    ]
    # 止点取 R2 的生效止 2005-01-01（不含）：边界只有 2003 一处内部分割
    plan = plan_query(rows, "X", "U", date(2000, 1, 1), date(2005, 1, 1))
    assert len(plan.segments) == 2  # 跨 5 年也只按有效期边界切，不逐日展开
    assert [s.delta_mm for s in plan.segments] == [Decimal("1"), Decimal("2")]
