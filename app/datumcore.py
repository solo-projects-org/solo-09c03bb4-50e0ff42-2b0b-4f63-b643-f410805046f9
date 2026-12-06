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

import threading
from collections import OrderedDict, deque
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


@dataclass(frozen=True)
class ComponentEvaluation:
    """一次「与目标无关」的连通分量核算结果（可跨目标查询复用）。

    对一个原子时段内同时有效的全部对照，从旧基准出发做带符号约束传播，
    连通关系、路径与冲突环只取决于「旧站 + 有效对照集合」，与本次查哪个
    目标基准无关；因此同一旧站换查多个目标时，这份核算只需做一次。
    """

    old_datum: str
    active_ids: tuple[int, ...]
    # H(n) - H(old_datum)；只包含旧基准所在连通分量内的基准
    dist: dict[str, Decimal]
    # BFS 树父指针：node -> (parent, parent->node 的实际步)
    parent: dict[str, tuple[str, Step]]
    # 分量内全部约束矛盾的证据（与目标无关，构造一次即可）
    conflicts: list[ConflictEvidence]


def _segment_note(
    old_datum: str,
    target_datum: str,
    status: str,
    active_count: int,
    conflict_count: int,
    path_len: int,
) -> str:
    """按结论生成分段说明文案（集中一处，保证缓存命中与直接核算口径一致）。"""
    if status == STATUS_MISSING:
        return (
            f"该时段内同时有效的 {active_count} 条对照中，"
            f"不存在从「{old_datum}」连通到统一基准「{target_datum}」的链路"
            "（直接对照或多基准中转均无），缺换算依据。"
        )
    if status == STATUS_CONFLICT:
        return (
            f"「{old_datum}」在本段已能连通到「{target_datum}」，"
            f"但 {conflict_count} 组同时有效的对照不能同时成立"
            "（带符号差值构成非零闭合环），需档案员复核原始对照后才能换算。"
        )
    return (
        f"本段 {active_count} 条有效对照构成的链路约束一致，"
        f"沿 {path_len} 条对照由「{old_datum}」换算到「{target_datum}」。"
    )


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
    # 本次查询实际新核算的对照组数（每个原子时段对应一组有效对照）
    groups_computed: int = 0
    # 本次查询直接复用既有核算结果的对照组数
    groups_reused: int = 0
    # 本次查询依据的已提交批次 id（无批次时为 None）
    batch_id: Optional[int] = None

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
            "groups_computed": self.groups_computed,
            "groups_reused": self.groups_reused,
            "batch_id": self.batch_id,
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


def evaluate_component(
    old_datum: str,
    active: list[Comparison],
) -> ComponentEvaluation:
    """对一个原子时段的有效对照做一次完整 BFS 约束传播核算。

    核算内容（连通性、BFS 路径、约束矛盾与冲突环）只依赖旧基准与有效对照
    集合，**与目标基准无关**：同一旧站换查不同目标时可直接复用本结果。
    按 id 排序保证 BFS 选路在同一份数据上确定可复现。
    """
    # 邻接表：每个端点记录 (邻点, 对照, 沿该方向的累加毫米差)。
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

    active_ids = tuple(r.id for r in sorted(active, key=lambda x: x.id))
    return ComponentEvaluation(
        old_datum=old_datum,
        active_ids=active_ids,
        dist=dist,
        parent=parent,
        conflicts=conflicts,
    )


def result_for_target(
    evaluation: ComponentEvaluation,
    target_datum: str,
    start: date,
    end: date,
    active_sorted: list[Comparison],
) -> SegmentResult:
    """从一份与目标无关的分量核算，按所查目标得出三态结论。

    三态判定顺序保持不变：先判连通（缺依据），再判分量内冲突。
    因此目标不在旧站连通分量内时一律报缺依据——即使旧站分量内存在
    互相冲突的对照，也不会把冲突算到不连通的目标头上。
    """
    active_ids = list(evaluation.active_ids)

    if target_datum not in evaluation.dist:
        return SegmentResult(
            start=start,
            end=end,
            status=STATUS_MISSING,
            active_ids=active_ids,
            delta_mm=None,
            path=[],
            conflicts=[],
            note=_segment_note(
                evaluation.old_datum, target_datum, STATUS_MISSING,
                len(active_ids), 0, 0,
            ),
            active_records=list(active_sorted),
        )

    if evaluation.conflicts:
        return SegmentResult(
            start=start,
            end=end,
            status=STATUS_CONFLICT,
            active_ids=active_ids,
            delta_mm=None,
            path=[],
            conflicts=evaluation.conflicts,
            note=_segment_note(
                evaluation.old_datum, target_datum, STATUS_CONFLICT,
                len(active_ids), len(evaluation.conflicts), 0,
            ),
            active_records=list(active_sorted),
        )

    path = _root_path(target_datum, evaluation.parent, evaluation.old_datum)
    delta = evaluation.dist[target_datum]
    return SegmentResult(
        start=start,
        end=end,
        status=STATUS_CONVERTIBLE,
        active_ids=active_ids,
        delta_mm=delta,
        path=path,
        conflicts=[],
        note=_segment_note(
            evaluation.old_datum, target_datum, STATUS_CONVERTIBLE,
            len(active_ids), 0, len(path),
        ),
        active_records=list(active_sorted),
    )


def evaluate_segment(
    old_datum: str,
    target_datum: str,
    start: date,
    end: date,
    active: list[Comparison],
) -> SegmentResult:
    """求解单个原子时段（保留原接口；内部改为分量核算 + 按目标出结论）。"""
    evaluation = evaluate_component(old_datum, active)
    active_sorted = sorted(active, key=lambda x: x.id)
    return result_for_target(evaluation, target_datum, start, end, active_sorted)


def plan_query(
    records: list[Comparison],
    old_datum: str,
    target_datum: str,
    q_start: date,
    q_end_exclusive: date,
    *,
    cache: Optional["EvaluationCache"] = None,
    batch_id: Optional[int] = None,
) -> QueryPlan:
    """对一份已提交的对照快照执行完整查询。

    传入 :class:`EvaluationCache` 时，每个原子时段的「旧站 + 有效对照集合」
    分量核算按对照内容签名缓存：同旧站、有效对照逐条相同的组只核算一次，
    换目标、缩短日期范围或并发查询都直接复用；换报后内容不同自动分键，
    换报退回内容相同的对照表则继续复用。不传缓存时行为与历史版本完全
    一致（逐段现场核算）。
    """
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
        batch_id=batch_id,
    )
    for start, end in build_segment_bounds(q_start, q_end_exclusive, records):
        active = [
            r
            for r in records
            if r.valid_from <= start and end <= r.valid_to
        ]
        active_sorted = sorted(active, key=lambda x: x.id)

        if cache is None:
            evaluation = evaluate_component(old_datum, active)
            plan.groups_computed += 1
        else:
            evaluation, was_reuse = cache.get_or_evaluate(
                old_datum=old_datum,
                active=active_sorted,
            )
            if was_reuse:
                plan.groups_reused += 1
            else:
                plan.groups_computed += 1

        plan.segments.append(
            result_for_target(evaluation, target_datum, start, end, active_sorted)
        )
    return plan


class EvaluationCache:
    """进程内线程安全的分量核算 LRU 缓存（不依赖 Flask / SQLite）。

    缓存键为 ``(旧站基准名, 有效对照内容签名)``，签名逐条包含对照 id、
    两个基准名、毫米差与生效起止：

    * 同旧站、有效对照逐条相同 -> 同一份 :class:`ComponentEvaluation`，
      换算关系与冲突只核算一次，与查询日期范围、目标基准、请求来源无关；
    * 换报后只要任一条对照内容不同，签名就不同，绝不会把旧核算误用到新表；
      而「换报退回」到内容相同的对照表时（即使批次号是新的），仍可直接
      复用此前的核算结果；
    * 并发命中同一键时，只允许一个线程执行核算，其余线程等待并复用同一
      结果（核算线程异常时等待者会自行重试，不会被坏结果污染）。

    每次查询使用哪份对照仍由请求开始时读取的数据库快照决定，缓存只存放
    纯计算结果、不持有数据库连接，因此换报事务不会被它阻塞。
    """

    def __init__(self, max_entries: int = 4096) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries 必须为正整数")
        self._max_entries = max_entries
        self._store: "OrderedDict[tuple, ComponentEvaluation]" = OrderedDict()
        # 每个键一把事件锁，保证同键并发只核算一次
        self._key_locks: dict[tuple, threading.Event] = {}
        self._guard = threading.Lock()
        # 进程级累计统计（页面/健康检查可观测）
        self._hits = 0
        self._misses = 0
        self._waits = 0
        self._evictions = 0

    @staticmethod
    def _signature(active: list[Comparison]) -> tuple:
        """有效对照集合的内容签名：任一字段不同即得到不同的键。"""
        return tuple(
            (
                r.id,
                r.datum_a,
                r.datum_b,
                r.delta_mm,
                r.valid_from,
                r.valid_to,
            )
            for r in active
        )

    def make_key(self, old_datum: str, active: list[Comparison]) -> tuple:
        return (old_datum, self._signature(active))

    def get_or_evaluate(
        self,
        old_datum: str,
        active: list[Comparison],
    ) -> tuple[ComponentEvaluation, bool]:
        """返回分量核算结果与「是否复用缓存」标记；同键并发只核算一次。"""
        key = self.make_key(old_datum, active)

        with self._guard:
            cached = self._store.get(key)
            if cached is not None:
                self._store.move_to_end(key)
                self._hits += 1
                return cached, True
            event = self._key_locks.get(key)
            if event is None:
                # 本线程负责核算
                event = threading.Event()
                self._key_locks[key] = event
                owner = True
            else:
                # 已有其他线程在核算同键，等待其结果
                owner = False
                self._waits += 1

        if not owner:
            event.wait()
            with self._guard:
                cached = self._store.get(key)
                if cached is not None:
                    self._hits += 1
                    return cached, True
                # 核算者失败（异常），等待者升级为核算者重试
                new_event = self._key_locks.get(key)
                if new_event is None:
                    new_event = threading.Event()
                    self._key_locks[key] = new_event
                event = new_event
                owner = True

        try:
            evaluation = evaluate_component(old_datum, active)
        except BaseException:
            with self._guard:
                # 唤醒等待者；它们在缓存里取不到结果会自行重试
                evt = self._key_locks.pop(key, None)
            if evt is not None:
                evt.set()
            raise

        with self._guard:
            self._store[key] = evaluation
            self._misses += 1
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
                self._evictions += 1
            evt = self._key_locks.pop(key, None)
        if evt is not None:
            evt.set()
        return evaluation, False

    def stats(self) -> dict[str, int]:
        """进程级缓存统计（累计值，跨请求）。"""
        with self._guard:
            return {
                "entries": len(self._store),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "waits": self._waits,
                "evictions": self._evictions,
            }

    def clear(self) -> None:
        """清空缓存（主要供测试使用）。"""
        with self._guard:
            self._store.clear()
            self._key_locks.clear()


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
