"""水位基准对照的核心领域逻辑（不依赖 Flask / SQLite，便于单测）。

CSV 中一条对照 ``(A, B, d, 生效起, 生效止)`` 的口径固定为：

    在有效期 [生效起, 生效止) 内，H_B - H_A = d（单位：毫米，带正负号）。

因此：
* 沿 A -> B 使用该对照时，换算累加值为 ``d``；
* 反向沿 B -> A 使用时，换算累加值取反为 ``-d``；
* 日期区间一律「含起不含止」，按日期边界切分，不逐日展开。

查询时把每个原子时段内同时有效的对照建成无向带权图：
* 旧基准到统一基准没有连通链        -> ``missing``  缺依据；
* 连通但同组对照的带符号约束互相矛盾（环闭合差 != 0）-> ``conflict`` 冲突，
  并给出能证实矛盾的环上对照与两条竞争路径；
* 所有约束一致                      -> ``convertible`` 可换算，给出毫米差与所据对照链。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Iterable, Optional

# ---- 状态常量与中文标签（页面/API 直接使用这些词） ----
STATUS_CONVERTIBLE = "convertible"
STATUS_MISSING = "missing"
STATUS_CONFLICT = "conflict"

STATUS_LABELS: dict[str, str] = {
    STATUS_CONVERTIBLE: "可换算",
    STATUS_MISSING: "缺依据",
    STATUS_CONFLICT: "冲突",
}

ZERO = Decimal("0")


def mm_text(value: Decimal, *, signed: bool = True) -> str:
    """把毫米差格式化为精确字符串；正数默认带 ``+`` 号。"""
    if value is None:
        return ""
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if signed and value > 0 and not text.startswith("+"):
        text = "+" + text
    return text


@dataclass(frozen=True)
class Comparison:
    """一条已入库的基准对照。"""

    id: int
    datum_a: str
    datum_b: str
    delta_mm: Decimal  # H(datum_b) - H(datum_a)，毫米
    valid_from: date
    valid_to: date  # 不含
    source: Optional[str] = None
    batch_id: Optional[int] = None


@dataclass(frozen=True)
class Step:
    """换算链上实际走过的一条对照（含实际方向与实际累加值）。"""

    comparison_id: int
    datum_a: str
    datum_b: str
    delta_mm: Decimal  # 记录原值：H_b - H_a
    traversal_from: str
    traversal_to: str
    signed_mm: Decimal  # 本步实际累加值（反向时已取反）
    valid_from: date
    valid_to: date
    source: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "comparison_id": self.comparison_id,
            "datum_a": self.datum_a,
            "datum_b": self.datum_b,
            "delta_mm": mm_text(self.delta_mm),
            "traversal_from": self.traversal_from,
            "traversal_to": self.traversal_to,
            "signed_mm": mm_text(self.signed_mm),
            "valid_from": self.valid_from.isoformat(),
            "valid_to": self.valid_to.isoformat(),
            "source": self.source,
        }


def reverse_step(step: Step) -> Step:
    """把一步反向使用：方向对调、毫米差取反。"""
    return Step(
        comparison_id=step.comparison_id,
        datum_a=step.datum_a,
        datum_b=step.datum_b,
        delta_mm=step.delta_mm,
        traversal_from=step.traversal_to,
        traversal_to=step.traversal_from,
        signed_mm=-step.signed_mm,
        valid_from=step.valid_from,
        valid_to=step.valid_to,
        source=step.source,
    )


@dataclass
class RouteEvidence:
    """指向同一基准的一条换算路径（用于展示两条互相矛盾的算法）。"""

    label: str
    target_node: str
    total_mm: Decimal
    steps: list[Step] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "target_node": self.target_node,
            "total_mm": mm_text(self.total_mm),
            "record_ids": [s.comparison_id for s in self.steps],
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass
class ConflictEvidence:
    """一组能证实矛盾的对照：一个非零闭合差的环 + 两条竞争路径。"""

    cycle: list[Step]
    cycle_sum_mm: Decimal
    routes: list[RouteEvidence]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_sum_mm": mm_text(self.cycle_sum_mm),
            "cycle": [s.to_dict() for s in self.cycle],
            "routes": [r.to_dict() for r in self.routes],
            "message": (
                f"环上 {len(self.cycle)} 条对照按行进方向求和为 "
                f"{mm_text(self.cycle_sum_mm)} mm ≠ 0，"
                "说明这组对照的带符号差值不能同时成立。"
            ),
        }


@dataclass
class SegmentResult:
    """一个原子时段的查询结论。"""

    start: date  # 含
    end: date  # 不含
    status: str
    active_ids: list[int]
    delta_mm: Optional[Decimal]
    path: list[Step]
    conflicts: list[ConflictEvidence]
    note: str = ""
    active_records: list[Comparison] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        if self.status == STATUS_CONVERTIBLE:
            basis_ids = [s.comparison_id for s in self.path]
        elif self.status == STATUS_CONFLICT:
            basis_ids = sorted(
                {s.comparison_id for c in self.conflicts for s in c.cycle}
            )
        else:
            basis_ids = list(self.active_ids)
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "end_inclusive": (self.end - timedelta(days=1)).isoformat(),
            "days": (self.end - self.start).days,
            "status": self.status,
            "status_label": STATUS_LABELS[self.status],
            "active_ids": self.active_ids,
            "active_count": len(self.active_ids),
            "active": [
                {
                    "id": r.id,
                    "datum_a": r.datum_a,
                    "datum_b": r.datum_b,
                    "delta_mm": mm_text(r.delta_mm),
                    "valid_from": r.valid_from.isoformat(),
                    "valid_to": r.valid_to.isoformat(),
                    "source": r.source,
                }
                for r in self.active_records
            ],
            "basis_ids": basis_ids,
            "delta_mm": mm_text(self.delta_mm) if self.delta_mm is not None else None,
            "path": [s.to_dict() for s in self.path],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "note": self.note,
        }


@dataclass
class QueryPlan:
    old_datum: str
    target_datum: str
    q_start: date
    q_end: date  # 不含
    segments: list[SegmentResult]

    def summary(self) -> dict[str, int]:
        counts = {STATUS_CONVERTIBLE: 0, STATUS_MISSING: 0, STATUS_CONFLICT: 0}
        for seg in self.segments:
            counts[seg.status] += 1
        return {
            "total": len(self.segments),
            STATUS_CONVERTIBLE: counts[STATUS_CONVERTIBLE],
            STATUS_MISSING: counts[STATUS_MISSING],
            STATUS_CONFLICT: counts[STATUS_CONFLICT],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": {
                "old_datum": self.old_datum,
                "target_datum": self.target_datum,
                "date_from": self.q_start.isoformat(),
                "date_to_exclusive": self.q_end.isoformat(),
                "date_to_inclusive": (self.q_end - timedelta(days=1)).isoformat(),
            },
            "summary": self.summary(),
            "segments": [s.to_dict() for s in self.segments],
        }


def datum_names(records: Iterable[Comparison]) -> list[str]:
    """返回现行对照中出现过的全部基准名（排序、去重）。"""
    names: set[str] = set()
    for r in records:
        names.add(r.datum_a)
        names.add(r.datum_b)
    return sorted(names)


def build_segment_bounds(
    q_start: date, q_end_exclusive: date, records: Iterable[Comparison]
) -> list[tuple[date, date]]:
    """按查询区间内出现的全部有效期边界切出原子时段。

    切分后每个原子时段内，每条对照要么整段有效、要么整段无效，
    因此不需要逐日展开。
    """
    if q_end_exclusive <= q_start:
        raise ValueError("查询日期区间为空：起始日必须早于截止日（不含）")

    bounds = {q_start, q_end_exclusive}
    for r in records:
        if q_start < r.valid_from < q_end_exclusive:
            bounds.add(r.valid_from)
        if q_start < r.valid_to < q_end_exclusive:
            bounds.add(r.valid_to)

    points = sorted(bounds)
    segments: list[tuple[date, date]] = []
    for lo, hi in zip(points, points[1:]):
        s = max(lo, q_start)
        e = min(hi, q_end_exclusive)
        if s < e:
            segments.append((s, e))
    return segments


def _root_path(
    node: str,
    parent: dict[str, tuple[str, Step]],
    root: str,
) -> list[Step]:
    """返回根基准 -> node 的树上路径（按实际行进方向的 Step 列表）。"""
    steps: list[Step] = []
    cur = node
    while cur != root:
        if cur not in parent:
            return []  # 理论上不会发生
        _p, step = parent[cur]
        steps.append(step)  # step 的方向是 parent -> cur
        cur = _p
    steps.reverse()
    return steps


def _build_cycle(
    u: str,
    v: str,
    edge_uv: Step,
    parent: dict[str, tuple[str, Step]],
    root: str,
) -> list[Step]:
    """对检测到矛盾的边 (u,v)，用 BFS 树拼出一个简单环。

    环的走向：LCA -> ... -> u，经矛盾边 u -> v，再 v -> ... -> LCA。
    """

    def ancestors(n: str) -> list[str]:
        chain = [n]
        cur = n
        while cur != root:
            p, _step = parent[cur]
            cur = p
            chain.append(cur)
        return chain

    au = ancestors(u)
    av = ancestors(v)
    av_set = set(av)
    lca = next(x for x in au if x in av_set)

    cycle: list[Step] = []

    # LCA -> u：把 u 到 LCA 的父边反向收集后倒序
    up_u: list[Step] = []
    cur = u
    while cur != lca:
        p, step = parent[cur]
        up_u.append(step)  # p -> cur
        cur = p
    cycle.extend(reversed(up_u))

    # 矛盾边本身（u -> v）
    cycle.append(edge_uv)

    # v -> LCA：沿父边向上，方向取反、差值取反
    cur = v
    while cur != lca:
        _p, step = parent[cur]
        cycle.append(reverse_step(step))
        cur = _p

    return cycle


def evaluate_segment(
    old_datum: str,
    target_datum: str,
    start: date,
    end: date,
    active: list[Comparison],
) -> SegmentResult:
    """求解单个原子时段。"""
    # 邻接表：每个端点记录 (邻点, 对照, 沿该方向的累加毫米差)。
    # 按 id 排序保证 BFS 选路在同一份数据上确定可复现。
    adj: dict[str, list[tuple[str, Comparison, Decimal]]] = {}
    for r in sorted(active, key=lambda x: x.id):
        adj.setdefault(r.datum_a, []).append((r.datum_b, r, r.delta_mm))
        adj.setdefault(r.datum_b, []).append((r.datum_a, r, -r.delta_mm))

    # dist[n] = H(n) - H(old_datum)，即旧基准 -> n 的换算毫米差
    dist: dict[str, Decimal] = {old_datum: ZERO}
    parent: dict[str, tuple[str, Step]] = {}
    queue: deque[str] = deque([old_datum])

    conflicts: list[ConflictEvidence] = []
    seen_cycle_keys: set[frozenset[int]] = set()

    while queue:
        u = queue.popleft()
        for v, r, weight_uv in adj.get(u, ()):
            edge_step = Step(
                comparison_id=r.id,
                datum_a=r.datum_a,
                datum_b=r.datum_b,
                delta_mm=r.delta_mm,
                traversal_from=u,
                traversal_to=v,
                signed_mm=weight_uv,
                valid_from=r.valid_from,
                valid_to=r.valid_to,
                source=r.source,
            )
            expected = dist[u] + weight_uv

            if v not in dist:
                dist[v] = expected
                parent[v] = (u, edge_step)
                queue.append(v)
                continue

            if dist[v] == expected:
                continue

            # 约束矛盾：用 BFS 树拼出证明环
            cycle_steps = _build_cycle(u, v, edge_step, parent, old_datum)
            cycle_key = frozenset(s.comparison_id for s in cycle_steps)
            if cycle_key in seen_cycle_keys:
                continue
            seen_cycle_keys.add(cycle_key)

            cycle_sum = sum((s.signed_mm for s in cycle_steps), ZERO)
            route_to_v_tree = RouteEvidence(
                label=f"沿已建立的对照链到「{v}」",
                target_node=v,
                total_mm=dist[v],
                steps=_root_path(v, parent, old_datum),
            )
            route_to_v_alt = RouteEvidence(
                label=f"经对照 #{r.id} 到「{v}」",
                target_node=v,
                total_mm=expected,
                steps=_root_path(u, parent, old_datum) + [edge_step],
            )
            conflicts.append(
                ConflictEvidence(
                    cycle=cycle_steps,
                    cycle_sum_mm=cycle_sum,
                    routes=[route_to_v_tree, route_to_v_alt],
                )
            )

    active_ids = [r.id for r in sorted(active, key=lambda x: x.id)]
    active_sorted = sorted(active, key=lambda x: x.id)

    if target_datum not in dist:
        return SegmentResult(
            start=start,
            end=end,
            status=STATUS_MISSING,
            active_ids=active_ids,
            delta_mm=None,
            path=[],
            conflicts=[],
            note=(
                f"该时段内同时有效的 {len(active)} 条对照中，"
                f"不存在从「{old_datum}」连通到统一基准「{target_datum}」的链路"
                "（直接对照或多基准中转均无），缺换算依据。"
            ),
            active_records=active_sorted,
        )

    if conflicts:
        return SegmentResult(
            start=start,
            end=end,
            status=STATUS_CONFLICT,
            active_ids=active_ids,
            delta_mm=None,
            path=[],
            conflicts=conflicts,
            note=(
                f"「{old_datum}」在本段已能连通到「{target_datum}」，"
                f"但 {len(conflicts)} 组同时有效的对照不能同时成立"
                "（带符号差值构成非零闭合环），需档案员复核原始对照后才能换算。"
            ),
            active_records=active_sorted,
        )

    path = _root_path(target_datum, parent, old_datum)
    delta = dist[target_datum]
    return SegmentResult(
        start=start,
        end=end,
        status=STATUS_CONVERTIBLE,
        active_ids=active_ids,
        delta_mm=delta,
        path=path,
        conflicts=[],
        note=(
            f"本段 {len(active)} 条有效对照构成的链路约束一致，"
            f"沿 {len(path)} 条对照由「{old_datum}」换算到「{target_datum}」。"
        ),
        active_records=active_sorted,
    )


def plan_query(
    records: list[Comparison],
    old_datum: str,
    target_datum: str,
    q_start: date,
    q_end_exclusive: date,
) -> QueryPlan:
    """对一份已提交的对照快照执行完整查询。"""
    old_datum = old_datum.strip()
    target_datum = target_datum.strip()
    if not old_datum:
        raise ValueError("请选择旧站基准")
    if not target_datum:
        raise ValueError("请选择统一高程基准")

    plan = QueryPlan(
        old_datum=old_datum,
        target_datum=target_datum,
        q_start=q_start,
        q_end=q_end_exclusive,
        segments=[],
    )
    for start, end in build_segment_bounds(q_start, q_end_exclusive, records):
        active = [
            r
            for r in records
            if r.valid_from <= start and end <= r.valid_to
        ]
        plan.segments.append(
            evaluate_segment(old_datum, target_datum, start, end, active)
        )
    return plan


def resolve_query_dates(
    date_from: date,
    date_to: date,
    end_inclusive: bool = True,
) -> tuple[date, date]:
    """把表单/API 的日期段转成半开区间 [起, 止)。

    页面与默认 API 口径：``date_to`` 为「截止日（含当日）」，
    故内部止点为 date_to + 1 天；``end_inclusive=False`` 时
    把 ``date_to`` 直接当作不含的止点。
    """
    if end_inclusive:
        return date_from, date_to + timedelta(days=1)
    return date_from, date_to
