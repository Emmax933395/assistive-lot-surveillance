"""按实际安装、在用期间与已收足观察的周期组织批次证据。

统计口径：
- 归属看整段在借期实际覆盖的确认安装；采购时间不参与归批。
- 同一 repeat_group 的连续报修只算一次事件；后续检验确认另一组件时，
  事件按确认组件归批，不再计入原组件批次。
- 主分母是已收足 followup_days 的周期，不因例检结果未回来而删除；
  例检覆盖率单独报告，避免结案慢的站点显得更可靠。
- 只有具备共同可比较的使用与巡检条件的分层才进入对照。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from .model import Attribution, Episode, Hold, Ledger, Loan, Part, covers
from .stats import (
    Comparison,
    Stratum,
    adjusted_p,
    cluster_permutation,
    stratified_exact,
)

CONFIRMED = frozenset({"confirmed", "unit_danger"})
PENDING = frozenset({"pending"})


@dataclass(frozen=True)
class Cycle:
    """一次已收足观察的借用周期。"""

    loan: Loan
    kind: str
    attribution: Attribution
    inspected: bool
    inspection: str | None

    @property
    def lot(self) -> str | None:
        return self.attribution.lot


@dataclass(frozen=True)
class Comparability:
    """两批是否具备共同可比较条件。"""

    comparable: bool
    shared_strata: tuple[str, ...]
    exposition: tuple[str, ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class Evidence:
    """某批次的证据与观察状态。"""

    lot: str
    kind: str
    events: tuple[Episode, ...]
    cycles: tuple[Cycle, ...]
    inspected_cycles: tuple[Cycle, ...]
    pending_episodes: tuple[Episode, ...]
    unresolved_episodes: tuple[Episode, ...]
    unresolved_cycles: tuple[Cycle, ...]

    @property
    def event_count(self) -> int:
        return len(self.events)

    @property
    def mature_cycles(self) -> int:
        """已收足 followup_days、可进入分母的周期。"""
        return len(self.cycles)

    @property
    def observed_count(self) -> int:
        return self.mature_cycles

    @property
    def inspected_count(self) -> int:
        return len(self.inspected_cycles)

    @property
    def missing_inspections(self) -> int:
        return self.mature_cycles - self.inspected_count

    def summary(self) -> dict[str, int]:
        return {
            "mature_cycles": self.mature_cycles,
            "inspected_cycles": self.inspected_count,
            "missing_inspections": self.missing_inspections,
            "confirmed_events": self.event_count,
            "pending_episodes": len(self.pending_episodes),
        }


@dataclass(frozen=True)
class PlanResult:
    lot: str
    kind: str
    classification: str  # none / signal / statistical / indeterminate（整批视角）
    comparison: Comparison | None
    adjusted_p: float | None
    reasons: tuple[str, ...]
    unit_dangers: tuple[Episode, ...] = ()

    @property
    def unit_danger(self) -> bool:
        return bool(self.unit_dangers)


@dataclass(frozen=True)
class Scenario:
    """把有争议记录放到不同支持范围后的结果。"""

    name: str
    description: str
    p_values: dict[str, float | None]
    classifications: dict[str, str]
    changes_conclusion: bool


@dataclass(frozen=True)
class Location:
    """暂停范围在某一时点对应的部件所在。"""

    part: str
    lot: str
    chair: str | None
    status: str  # on_loan / in_stock / off_chair / unlocated / unknown
    detail: str = ""


@dataclass(frozen=True)
class Sitting:
    """某把椅子当下的出借判断。"""

    chair: str
    station: str
    allowed: bool
    reasons: tuple[str, ...]
    holds: tuple[str, ...]
    parts: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SwapImpact:
    """一次实际换件对范围、通知与分母的影响。"""

    chair: str
    at: date
    removed: tuple[str, ...]
    installed: str
    kind: str
    closed_loans: tuple[str, ...]
    holds_before: tuple[str, ...]
    holds_after: tuple[str, ...]
    notifications: tuple[str, ...]
    denominator_before: dict[str, int]
    denominator_after: dict[str, int]
    forecast_before: dict[str, int]
    forecast_after: dict[str, int]
    events_before: dict[str, int]
    events_after: dict[str, int]
    released_holds: tuple[str, ...]
    future_lot_from: tuple[str, ...]
    future_lot_to: str
    weekly_cadence: float
    ledger: Ledger = field(repr=False, compare=False)
    changed_cycles: tuple[dict, ...] = ()

    def delta(self, before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
        return {
            lot: after.get(lot, 0) - before.get(lot, 0)
            for lot in sorted(set(before) | set(after))
        }

    @property
    def denominator_delta(self) -> dict[str, int]:
        return self.delta(self.denominator_before, self.denominator_after)

    @property
    def forecast_delta(self) -> dict[str, int]:
        return self.delta(self.forecast_before, self.forecast_after)

    @property
    def events_delta(self) -> dict[str, int]:
        return self.delta(self.events_before, self.events_after)

    @property
    def projected_weekly_transfer(self) -> dict[str, float]:
        """后续每周预计从旧批次转到新批次的周期数（按该椅历史节奏）。"""
        transfer: dict[str, float] = {}
        for lot in self.future_lot_from:
            if lot == self.future_lot_to:
                continue
            transfer[lot] = transfer.get(lot, 0.0) - self.weekly_cadence
            transfer[self.future_lot_to] = transfer.get(self.future_lot_to, 0.0) + self.weekly_cadence
        return {lot: round(value, 3) for lot, value in sorted(transfer.items())}


class Analysis:
    """围绕某一“分析时点”的全部视图。"""

    def __init__(self, ledger: Ledger, as_of: date):
        self.ledger = ledger
        self.as_of = as_of
        self.plan = ledger.plan
        self._episodes = ledger.episodes()

    # ------------------------------------------------------------------ 基础
    @property
    def episodes(self) -> tuple[Episode, ...]:
        return tuple(self._episodes)

    def mature(self, loan: Loan) -> bool:
        return loan.end is not None and loan.end + timedelta(days=self.plan.followup_days) <= self.as_of

    def cycles(self, kind: str, mature_only: bool = True) -> list[Cycle]:
        result = []
        for loan in self.ledger.loans:
            if mature_only and not self.mature(loan):
                continue
            attribution = self.ledger.attribution(loan.chair, kind, loan.start, loan.end)
            inspections = self.ledger.inspections_of_loan(loan.id)
            result.append(
                Cycle(
                    loan=loan,
                    kind=kind,
                    attribution=attribution,
                    inspected=bool(inspections),
                    inspection=inspections[0].id if inspections else None,
                )
            )
        return result

    def events(self, kind: str, include_pending: bool = False) -> list[Episode]:
        statuses = set(CONFIRMED)
        if include_pending:
            statuses |= PENDING
        return [episode for episode in self._episodes if episode.kind == kind and episode.status in statuses]

    def _event_attribution(self, episode: Episode, kind: str) -> Attribution:
        if episode.kind != kind:
            return Attribution("unrecorded")
        if episode.attribution.usable:
            return episode.attribution
        loan = self.ledger.loan(episode.loan_id)
        return self.ledger.attribution(loan.chair, kind, loan.start, loan.end)

    # ------------------------------------------------------------- 批次证据
    def _lot_of_event(self, episode: Episode, kind: str) -> str | None:
        if episode.kind != kind:
            return None
        attribution = self._event_attribution(episode, kind)
        return attribution.lot if attribution.usable else None

    def _event_lot(self, episode: Episode, kind: str, gap_possible: bool = False) -> str | None:
        if episode.kind != kind:
            return None
        attribution = self._event_attribution(episode, kind)
        if attribution.usable:
            return attribution.lot
        if gap_possible and attribution.basis == "possible":
            return attribution.possible_lot
        return None

    def evidence(self, lot: str, kind: str, include_pending: bool = False) -> Evidence:
        events = [
            episode
            for episode in self.events(kind, include_pending)
            if self._lot_of_event(episode, kind) == lot
        ]
        cycles = [
            cycle
            for cycle in self.cycles(kind)
            if cycle.attribution.usable and cycle.attribution.lot == lot
        ]
        pending = [
            episode
            for episode in self._episodes
            if episode.kind == kind
            and episode.status == "pending"
            and self._lot_of_event(episode, kind) == lot
        ]
        unresolved_events = [
            episode
            for episode in self._episodes
            if episode.kind == kind and self._lot_of_event(episode, kind) is None
        ]
        unresolved_cycles = [
            cycle for cycle in self.cycles(kind) if not cycle.attribution.usable
        ]
        return Evidence(
            lot=lot,
            kind=kind,
            events=tuple(events),
            cycles=tuple(cycles),
            inspected_cycles=tuple(cycle for cycle in cycles if cycle.inspected),
            pending_episodes=tuple(pending),
            unresolved_episodes=tuple(unresolved_events),
            unresolved_cycles=tuple(unresolved_cycles),
        )

    # --------------------------------------------------------------- 可比性
    def comparability(self, lot: str, kind: str, strata_by: tuple[str, ...] = ("station",)) -> Comparability:
        """不同批次只有共享分层、且使用/巡检条件相近时才可对照。"""
        lots = [name for name in self.ledger.lots_of_kind(kind) if name != lot]
        if not lots:
            return Comparability(False, (), (), ("没有其他可比批次",))
        cycles = [cycle for cycle in self.cycles(kind) if cycle.attribution.usable]
        exposed = [cycle for cycle in cycles if cycle.lot == lot]
        control = [cycle for cycle in cycles if cycle.lot in lots]

        def key(cycle: Cycle) -> tuple[str, ...]:
            return tuple(getattr(cycle.loan, field) for field in strata_by)

        shared = tuple(sorted({key(cycle) for cycle in exposed} & {key(cycle) for cycle in control}))
        problems: list[str] = []
        if not shared:
            problems.append("没有共同的承接站点/使用条件，不可对照")
        coverage = []
        for group in (exposed, control):
            inspected = sum(1 for cycle in group if cycle.inspected)
            coverage.append(inspected / len(group) if group else 0.0)
        if coverage and abs(coverage[0] - coverage[1]) > 0.15:
            problems.append(f"巡检覆盖率差异过大（{coverage[0]:.0%} 对 {coverage[1]:.0%}）")
        return Comparability(not problems, tuple("/".join(item) for item in shared), tuple(lots), tuple(problems))

    # ----------------------------------------------------------------- 比较
    def _strata(
        self,
        lot: str,
        kind: str,
        strata_by: tuple[str, ...] = ("station",),
        include_pending: bool = False,
        denominator: str = "all",
        events: str = "confirmed",
        gap_possible: bool = False,
    ) -> list[Stratum]:
        lots = self.ledger.lots_of_kind(kind)
        buckets: dict[tuple[str, ...], list[int]] = {}

        def bucket(loan: Loan) -> list[int]:
            key = tuple(getattr(loan, field) for field in strata_by)
            return buckets.setdefault(key, [0, 0, 0, 0])

        for cycle in self.cycles(kind):
            if denominator == "inspected" and not cycle.inspected:
                continue
            attribution = cycle.attribution
            if attribution.usable:
                cycle_lot = attribution.lot
            elif gap_possible and attribution.basis == "possible":
                cycle_lot = attribution.possible_lot
            else:
                continue
            if not cycle_lot or cycle_lot not in lots:
                continue
            slot = bucket(cycle.loan)
            if cycle_lot == lot:
                slot[0] += 1
            else:
                slot[1] += 1

        if events == "symptom":
            for inspection in self.ledger.inspections:
                if inspection.finding != "loose":
                    continue
                loan = self.ledger.loan(inspection.loan)
                if not self.mature(loan):
                    continue
                attribution = self.ledger.attribution_at(loan.chair, kind, inspection.at)
                if not attribution.usable or not attribution.lot or attribution.lot not in lots:
                    continue
                slot = bucket(loan)
                if attribution.lot == lot:
                    slot[2] += 1
                else:
                    slot[3] += 1
        else:
            for episode in self.events(kind, include_pending):
                event_lot = self._event_lot(episode, kind, gap_possible)
                if not event_lot or event_lot not in lots:
                    continue
                slot = bucket(self.ledger.loan(episode.loan_id))
                if event_lot == lot:
                    slot[2] += 1
                else:
                    slot[3] += 1

        return [
            Stratum("/".join(values), exposed_n, control_n, exposed_k, control_k)
            for values, (exposed_n, control_n, exposed_k, control_k) in sorted(buckets.items())
            if exposed_n + control_n
        ]

    def compare(
        self,
        lot: str,
        kind: str,
        strata_by: tuple[str, ...] = ("station",),
        include_pending: bool = False,
        denominator: str = "all",
        events: str = "confirmed",
        gap_possible: bool = False,
    ) -> Comparison | None:
        strata = self._strata(
            lot, kind, strata_by, include_pending, denominator, events, gap_possible
        )
        if not any(stratum.exposed_n and stratum.control_n for stratum in strata):
            return None
        return stratified_exact(strata)

    def cluster_p(self, lot: str, kind: str, seed: int = 20260702) -> float | None:
        """以整椅为置换单位的敏感性检验。"""
        lots = self.ledger.lots_of_kind(kind)
        cycles = [
            cycle
            for cycle in self.cycles(kind)
            if cycle.attribution.usable and cycle.attribution.lot in lots
        ]
        events: dict[str, int] = {}
        for episode in self.events(kind):
            episode_lot = self._lot_of_event(episode, kind)
            if episode_lot in lots:
                events[episode.loan_id] = events.get(episode.loan_id, 0) + 1
        by_chair: dict[str, dict] = {}
        for cycle in cycles:
            info = by_chair.setdefault(
                cycle.loan.chair,
                {
                    "station": cycle.loan.station,
                    "exposed": cycle.attribution.lot == lot,
                    "cycles": 0,
                    "events": 0,
                },
            )
            info["cycles"] += 1
        for loan_id, count in events.items():
            loan = self.ledger.loan(loan_id)
            if loan.chair in by_chair:
                by_chair[loan.chair]["events"] += count
        clusters = [
            (info["station"], info["exposed"], info["cycles"], info["events"])
            for info in by_chair.values()
        ]
        return cluster_permutation(clusters, seed=seed)

    # ------------------------------------------------------------------ 结论
    def unit_dangers(self) -> list[dict]:
        """现场确认的单件危险：立即影响该件，不等待整批统计。"""
        actions = []
        for episode in self._episodes:
            if episode.status != "unit_danger":
                continue
            actions.append(
                {
                    "group": episode.group,
                    "episode": episode,
                    "chair": episode.chair,
                    "lot": episode.attribution.lot,
                    "kind": episode.kind,
                    "action": self.plan.unit_action,
                    "reason": f"{episode.group} 现场确认单件危险（{episode.kind}）",
                }
            )
        return actions

    def assess(self, lot: str, kind: str) -> PlanResult:
        evidence = self.evidence(lot, kind)
        reasons: list[str] = []
        unit = tuple(
            item["episode"]
            for item in self.unit_dangers()
            if item["lot"] == lot and item["kind"] == kind
        )
        if unit:
            reasons.append(
                f"{unit[0].group} 为现场确认的单件危险，立即影响该件；整批证据弱也照常处置"
            )
        comparability = self.comparability(lot, kind)
        comparison = None
        adjusted = None
        if not comparability.comparable:
            reasons.extend(comparability.problems)
            return PlanResult(lot, kind, "indeterminate", None, None, tuple(reasons), unit)
        comparison = self.compare(lot, kind)
        if comparison is None:
            reasons.append("没有同时具备暴露与对照的分层")
            return PlanResult(lot, kind, "indeterminate", None, None, tuple(reasons), unit)
        p_value = comparison.p_value
        adjusted = adjusted_p(p_value, self.plan.review_limit)
        reasons.append(
            f"分层精确检验 p={p_value:.4g}，按每批最多 {self.plan.review_limit} 次复看校正后 {adjusted:.4g}"
        )
        if evidence.observed_count < self.plan.min_supported:
            reasons.append(
                f"可比观察周期 {evidence.observed_count} 少于最少 {self.plan.min_supported}"
            )
            return PlanResult(lot, kind, "indeterminate", comparison, adjusted, tuple(reasons), unit)
        if adjusted <= self.plan.false_alarm_budget:
            reasons.append("达到暂缓再次出借的统计证据界限")
            return PlanResult(lot, kind, "statistical", comparison, adjusted, tuple(reasons), unit)
        if p_value <= self.plan.false_alarm_budget:
            reasons.append("未校正的探索信号，尚不足以要求暂缓")
            return PlanResult(lot, kind, "signal", comparison, adjusted, tuple(reasons), unit)
        reasons.append("未发现高于可比批次的统计信号")
        return PlanResult(lot, kind, "none", comparison, adjusted, tuple(reasons), unit)

    def assess_all(self) -> list[PlanResult]:
        return [
            self.assess(lot, kind)
            for kind in sorted({part.kind for part in self.ledger.parts.values()})
            for lot in self.ledger.lots_of_kind(kind)
        ]

    # -------------------------------------------------------------- 敏感性
    def scenarios(self, kind: str) -> list[Scenario]:
        """把有争议记录放入不同支持范围，观察结论是否改变。"""
        lots = self.ledger.lots_of_kind(kind)
        definitions = [
            (
                "primary",
                "确认组件、全部已收足观察周期、按站点分层",
                dict(),
            ),
            (
                "station_load",
                "再按使用负荷分层，检验站点内负荷构成的影响",
                dict(strata_by=("station", "load")),
            ),
            (
                "cluster",
                "以整椅为置换单位，处理站点集中使用带来的相关",
                dict(cluster=True),
            ),
            (
                "inspected_only",
                "分母只计已返回例检结果的周期",
                dict(denominator="inspected"),
            ),
            (
                "include_pending",
                "等待复检的报修也先计为事件",
                dict(include_pending=True),
            ),
            (
                "gap_possible",
                "装卸空档按当时未登记部件推断可能批次",
                dict(gap_possible=True),
            ),
            (
                "symptom_scope",
                "把松脱症状按症状组件归批，不采用后续检验改判",
                dict(events="symptom"),
            ),
        ]
        results = []
        for name, description, options in definitions:
            p_values: dict[str, float | None] = {}
            classifications: dict[str, str] = {}
            for lot in lots:
                comparability = self.comparability(
                    lot, kind, options.get("strata_by", ("station",))
                )
                if not comparability.comparable:
                    p_values[lot] = None
                    classifications[lot] = "indeterminate"
                    continue
                if options.get("cluster"):
                    p_value = self.cluster_p(lot, kind)
                else:
                    comparison = self.compare(lot, kind, **options)  # type: ignore[arg-type]
                    p_value = comparison.p_value if comparison else None
                p_values[lot] = p_value
                if p_value is None:
                    classifications[lot] = "indeterminate"
                elif adjusted_p(p_value, self.plan.review_limit) <= self.plan.false_alarm_budget:
                    classifications[lot] = "statistical"
                elif p_value <= self.plan.false_alarm_budget:
                    classifications[lot] = "signal"
                else:
                    classifications[lot] = "none"
            results.append(Scenario(name, description, p_values, classifications, False))
        base = results[0].classifications
        return [
            Scenario(item.name, item.description, item.p_values, item.classifications,
                     any(item.classifications[lot] != base[lot] for lot in lots))
            for item in results
        ]

    # ------------------------------------------------------------ 待处理清单
    def unresolved(self, kind: str) -> dict[str, list]:
        pending = [
            episode
            for episode in self._episodes
            if episode.kind == kind
            and any(
                item["state"] in {"awaiting_recheck", "recheck_failed"}
                for item in self.recheck_state(episode.chair, kind)
                if item["episode"].group == episode.group
            )
        ]
        unresolved_episodes = [
            episode
            for episode in self._episodes
            if episode.kind == kind and self._lot_of_event(episode, kind) is None
        ]
        unresolved_cycles = [
            cycle for cycle in self.cycles(kind) if not cycle.attribution.usable
        ]
        missing = [
            cycle
            for lot in self.ledger.lots_of_kind(kind)
            for cycle in self.evidence(lot, kind).cycles
            if not cycle.inspected
        ]
        return {
            "pending": pending,
            "unresolved_episodes": unresolved_episodes,
            "unresolved_cycles": unresolved_cycles,
            "missing_inspections": missing,
            "slow_stations": self._slow_stations(kind),
        }

    def _slow_stations(self, kind: str) -> list[dict]:
        """按站点比较例检回收速度，防止慢站点仅因结果少而显得可靠。"""
        rows: dict[str, dict] = {}
        for cycle in self.cycles(kind):
            if not cycle.attribution.usable:
                continue
            station = cycle.loan.station
            info = rows.setdefault(station, {"cycles": 0, "inspected": 0, "delays": []})
            info["cycles"] += 1
            if cycle.inspected:
                info["inspected"] += 1
                inspection = self.ledger.inspections_of_loan(cycle.loan.id)[0]
                info["delays"].append((inspection.at - cycle.loan.end).days)
        result = []
        for station, info in sorted(rows.items()):
            delays = sorted(info["delays"])
            median = delays[len(delays) // 2] if delays else None
            result.append(
                {
                    "station": station,
                    "cycles": info["cycles"],
                    "inspected": info["inspected"],
                    "coverage": info["inspected"] / info["cycles"] if info["cycles"] else 0.0,
                    "median_delay": median,
                }
            )
        return result

    def forecast_denominator(
        self, kind: str, lot: str, days: int = 7, reference: date | None = None
    ) -> int:
        """下一周将收足观察、可进入分母的周期数。"""
        reference = reference or self.as_of
        horizon = reference + timedelta(days=days)
        count = 0
        for loan in self.ledger.loans:
            if loan.end is None:
                continue
            ready = loan.end + timedelta(days=self.plan.followup_days)
            if reference < ready <= horizon:
                attribution = self.ledger.attribution(loan.chair, kind, loan.start, loan.end)
                if attribution.usable and attribution.lot == lot:
                    count += 1
        return count

    # ------------------------------------------------------------------ 暂停
    def hold(self, hold_id: str) -> Hold:
        for item in self.ledger.holds:
            if item.id == hold_id:
                return item
        raise KeyError(hold_id)

    def hold_parts(self, hold_id: str) -> list[Part]:
        hold = self.hold(hold_id)
        if hold.scope == "lot":
            return [part for part in self.ledger.parts.values() if part.lot == hold.key]
        parts: list[str] = []
        for kind in sorted({item.kind for item in self.ledger.parts.values()}):
            attribution = self.ledger.attribution_at(hold.key, kind, hold.active_from)
            parts.extend(attribution.parts)
        return [self.ledger.parts[part] for part in sorted(set(parts))]

    def locations(self, hold_id: str, at: date | None = None) -> list[Location]:
        """批准范围在某一时点对应的库存、在借与无法定位部件。"""
        at = at or self.as_of
        result = []
        for part in self.hold_parts(hold_id):
            installation = self._installation_at(part.part, at)
            if installation is not None:
                active = self.ledger.loans_at(installation.chair, at)
                if active:
                    result.append(
                        Location(part.part, part.lot, installation.chair, "on_loan", active[0].id)
                    )
                else:
                    result.append(
                        Location(part.part, part.lot, installation.chair, "in_stock", "回站未借出")
                    )
                continue
            prior = [item for item in self.ledger.part_installations(part.part) if item.valid_from <= at]
            if prior and prior[-1].valid_to is not None:
                result.append(
                    Location(
                        part.part,
                        part.lot,
                        prior[-1].chair,
                        "off_chair",
                        f"自 {prior[-1].valid_to} 拆下后无再装记录",
                    )
                )
            else:
                result.append(Location(part.part, part.lot, None, "unlocated", "无任何安装记录"))
        return result

    def _installation_at(self, part: str, at: date):
        for item in self.ledger.part_installations(part):
            if covers(item.valid_from, item.valid_to, at):
                return item
        return None

    def active_holds_for_chair(self, chair: str, at: date | None = None) -> list[Hold]:
        at = at or self.as_of
        active = []
        for hold in self.ledger.holds:
            if hold.scope == "chair" and hold.key == chair and hold.active_from <= at:
                active.append(hold)
            elif hold.scope == "lot":
                for kind in sorted({item.kind for item in self.ledger.parts.values()}):
                    attribution = self.ledger.attribution_at(chair, kind, at)
                    if hold.key in attribution.lots:
                        active.append(hold)
                        break
        return sorted({item.id: item for item in active}.values(), key=lambda item: item.id)

    def recheck_state(self, chair: str, kind: str) -> list[dict]:
        """区分“等待复检”“已复检合格”“复检不满意”。

        只有 reason=recheck 的检验才算复检；例行检查不改变未了状态。
        """
        result = []
        for episode in self._episodes:
            if episode.chair != chair or episode.kind != kind:
                continue
            rechecks = [
                inspection
                for record in episode.records
                for inspection in self.ledger.inspections_of_loan(record.loan)
                if inspection.is_recheck and inspection.at >= episode.first_at
            ]
            passed = [item for item in rechecks if item.passed]
            failed = [item for item in rechecks if not item.passed]
            if failed:
                state = "recheck_failed"
            elif passed:
                state = "recheck_passed"
            elif episode.status == "pending":
                state = "awaiting_recheck"
            else:
                state = "closed"
            result.append(
                {
                    "episode": episode,
                    "state": state,
                    "inspections": tuple(item.id for item in rechecks),
                }
            )
        return result

    def sitting(self, chair: str, at: date | None = None) -> Sitting:
        """用当下部件及相关未了检查判断能否借出。"""
        at = at or self.as_of
        reasons: list[str] = []
        holds = self.active_holds_for_chair(chair, at)
        parts: list[tuple[str, str]] = []
        for kind in sorted({item.kind for item in self.ledger.parts.values()}):
            attribution = self.ledger.attribution_at(chair, kind, at)
            parts.extend((part, self.ledger.lot_of(part)) for part in attribution.parts)
            if not attribution.parts:
                reasons.append(f"{kind} 无实际安装记录")
            elif attribution.basis == "candidate":
                reasons.append(f"{kind} 仅有候选安装")
            open_states = [
                item
                for item in self.recheck_state(chair, kind)
                if item["state"] == "awaiting_recheck"
                or (item["state"] == "recheck_failed" and item["episode"].status == "pending")
            ]
            if open_states:
                reasons.append(
                    f"{kind} 有未了复检："
                    + ",".join(item["episode"].group for item in open_states)
                )
        for hold in holds:
            reasons.append(f"{hold.id} 暂停 {hold.scope}:{hold.key}")
        unit = [
            item
            for item in self.unit_dangers()
            if item["chair"] == chair and item["episode"].status == "unit_danger"
        ]
        for item in unit:
            reasons.append(f"单件危险：{item['episode'].group}（{item['action']}）")
        allowed = not holds and not unit and not any(
            ("无实际安装" in reason) or ("未了复检" in reason) or ("候选安装" in reason)
            for reason in reasons
        )
        return Sitting(
            chair,
            self.ledger.chair_station(chair, at),
            allowed,
            tuple(reasons),
            tuple(hold.id for hold in holds),
            tuple(parts),
        )

    # ---------------------------------------------------------- 补录与解除
    def backfill_impact(
        self,
        part: str,
        chair: str,
        valid_from: date,
        valid_to: date | None = None,
    ) -> dict:
        """装卸补录对定位与统计信号的影响。"""
        before_locations = {
            hold.id: self.locations(hold.id) for hold in self.ledger.holds
        }
        before_assess = {result.lot: result for result in self.assess_all()}
        ledger = self.ledger.add_installation(part, chair, valid_from, valid_to)
        after = Analysis(ledger, self.as_of)
        after_locations = {hold.id: after.locations(hold.id) for hold in ledger.holds}
        after_assess = {result.lot: result for result in after.assess_all()}
        location_changes = []
        for hold_id in before_locations:
            before = {item.part: item for item in before_locations[hold_id]}
            for item in after_locations[hold_id]:
                prior = before.get(item.part)
                if prior is None or prior.status != item.status or prior.chair != item.chair:
                    location_changes.append(
                        {
                            "hold": hold_id,
                            "part": item.part,
                            "before": prior.status if prior else "?",
                            "after": item.status,
                            "chair": item.chair,
                        }
                    )
        assessment_changes = []
        for lot, prior in before_assess.items():
            current = after_assess[lot]
            if prior.classification != current.classification or (
                prior.comparison and current.comparison
                and abs(prior.comparison.p_value - current.comparison.p_value) > 1e-9
            ):
                assessment_changes.append(
                    {
                        "lot": lot,
                        "before": prior.classification,
                        "after": current.classification,
                        "p_before": prior.comparison.p_value if prior.comparison else None,
                        "p_after": current.comparison.p_value if current.comparison else None,
                    }
                )
        return {
            "location_changes": location_changes,
            "assessment_changes": assessment_changes,
            "notifications_to_follow_up": self._notifications_after_backfill(
                ledger, before_locations, after_locations
            ),
            "ledger": ledger,
        }

    def _notifications_after_backfill(
        self,
        ledger: Ledger,
        before: dict[str, list[Location]],
        after: dict[str, list[Location]],
    ) -> list[dict]:
        """补录改变定位后，已经发出的通知仍要有人跟进。"""
        followups = []
        for hold_id, after_locations in after.items():
            hold_before = {item.part: item for item in before[hold_id]}
            hold = next(item for item in self.ledger.holds if item.id == hold_id)
            for location in after_locations:
                prior = hold_before.get(location.part)
                if prior is None or prior.status == location.status and prior.chair == location.chair:
                    continue
                analysis = Analysis(ledger, self.as_of)
                affected = set()
                for chair in {prior.chair, location.chair}:
                    if not chair:
                        continue
                    for loan in ledger.loans_of_chair(chair):
                        if loan.start <= self.as_of:
                            affected.add(loan.household)
                followups.append(
                    {
                        "hold": hold.id,
                        "part": location.part,
                        "status_before": prior.status if prior else None,
                        "status_after": location.status,
                        "chair_before": prior.chair if prior else None,
                        "chair_after": location.chair,
                        "notified": sorted(affected),
                        "note": "补录改变定位，需按新位置核对已通知个案",
                    }
                )
        return followups

    def release_hold(self, hold_id: str) -> dict:
        """批准解除只适用于查清或复检合格的范围。"""
        hold = self.hold(hold_id)
        locations = self.locations(hold_id)
        releasable: list[str] = []
        blocked: list[dict] = []
        for location in locations:
            reason = ""
            if location.status == "unlocated":
                reason = "仍无法定位"
            elif location.status == "off_chair":
                reason = "拆下后去向未查清"
            elif location.status == "on_loan":
                reason = "仍在借用中"
            else:
                pending = [
                    item["episode"].group
                    for item in self.recheck_state(location.chair, self.ledger.kind_of(location.part))
                    if item["state"] == "awaiting_recheck"
                ]
                if pending:
                    reason = f"复检未完成：{','.join(pending)}"
            if reason:
                blocked.append({"part": location.part, "reason": reason})
            else:
                releasable.append(location.part)
        remaining = [item.id for item in self.ledger.holds if item.id != hold_id]
        ledger = Ledger(
            self.ledger.parts.values(),
            self.ledger.installations,
            self.ledger.loans,
            self.ledger.inspections,
            self.ledger.repairs,
            [item for item in self.ledger.holds if item.id != hold_id],
            self.plan,
        )
        affected_chairs = {
            item.chair for item in ledger.installations if item.chair and item.part in releasable
        }
        still_blocked = [
            chair for chair in sorted(affected_chairs)
            if Analysis(ledger, self.as_of).sitting(chair).holds
        ]
        return {
            "hold": hold_id,
            "releasable": releasable,
            "blocked": blocked,
            "remaining_holds": remaining,
            "chairs_still_held_by_other_scope": still_blocked,
            "ledger": ledger,
        }

    def swap_impact(self, chair: str, new_part: str, at: date) -> SwapImpact:
        """一次实际换件对剩余暂停、通知与下一周分母的影响。"""
        kind = self.ledger.parts[new_part].kind
        held_before = [item.id for item in self.active_holds_for_chair(chair, at)]
        notifications = {item.notified_household for item in self.ledger.holds if item.id in held_before}
        affected_loans = [
            loan for loan in self.ledger.loans if loan.chair == chair and loan.start <= at
        ]
        notifications.update(loan.household for loan in affected_loans)
        denominator_before = {
            lot: len(
                [
                    cycle
                    for cycle in self.cycles(kind)
                    if cycle.attribution.usable and cycle.attribution.lot == lot
                ]
            )
            for lot in self.ledger.lots_of_kind(kind)
        }
        events_before = self._events_by_lot(kind)
        swapped = self.ledger.swap_part(chair, new_part, at, kind)
        after = Analysis(swapped, self.as_of)
        held_after = [item.id for item in after.active_holds_for_chair(chair, at)]
        denominator_after = {
            lot: len(
                [
                    cycle
                    for cycle in after.cycles(kind)
                    if cycle.attribution.usable and cycle.attribution.lot == lot
                ]
            )
            for lot in swapped.lots_of_kind(kind)
        }
        forecast_after = {
            lot: after.forecast_denominator(kind, lot, reference=at)
            for lot in swapped.lots_of_kind(kind)
        }
        forecast_before = {
            lot: self.forecast_denominator(kind, lot, reference=at)
            for lot in self.ledger.lots_of_kind(kind)
        }
        note = swapped.swap_note or {}
        history = self.ledger.loans_of_chair(chair)
        span_days = max(1, (at - history[0].start).days) if history else 1
        cadence = len(history) / (span_days / 7)
        before_cycles = {
            cycle.loan.id: (
                cycle.loan.chair,
                cycle.attribution.basis + ":" + ",".join(cycle.attribution.lots),
            )
            for cycle in self.cycles(kind)
        }
        changed_cycles = []
        for cycle in after.cycles(kind):
            key = cycle.attribution.basis + ":" + ",".join(cycle.attribution.lots)
            prior = before_cycles.get(cycle.loan.id, (cycle.loan.chair, None))
            if prior[1] != key:
                changed_cycles.append(
                    {
                        "loan": cycle.loan.id,
                        "chair": cycle.loan.chair,
                        "before": prior[1],
                        "after": key,
                        "donor_side": cycle.loan.chair != chair,
                    }
                )
        return SwapImpact(
            chair=chair,
            at=at,
            removed=tuple(note.get("removed", ())),
            installed=new_part,
            kind=kind,
            closed_loans=tuple(note.get("closed_loans", ())),
            holds_before=tuple(held_before),
            holds_after=tuple(held_after),
            notifications=tuple(sorted(notifications)),
            denominator_before=denominator_before,
            denominator_after=denominator_after,
            forecast_before=forecast_before,
            forecast_after=forecast_after,
            events_before=events_before,
            events_after=after._events_by_lot(kind),
            released_holds=tuple(hold for hold in held_before if hold not in held_after),
            future_lot_from=tuple(note.get("from_lots", ())),
            future_lot_to=note.get("to_lot", self.ledger.parts[new_part].lot),
            weekly_cadence=round(cadence, 3),
            changed_cycles=tuple(changed_cycles),
            ledger=swapped,
        )

    def _events_by_lot(self, kind: str) -> dict[str, int]:
        counts = {lot: 0 for lot in self.ledger.lots_of_kind(kind)}
        for episode in self.events(kind):
            lot = self._lot_of_event(episode, kind)
            if lot in counts:
                counts[lot] += 1
        return counts

    # ------------------------------------------------------------ 工作点视图
    def gap_cycles(self, kind: str) -> list[dict]:
        """装卸记录有空档的周期：保留可能所在的整椅、时间与部件。"""
        rows = []
        for cycle in self.cycles(kind):
            if cycle.attribution.usable:
                continue
            rows.append(
                {
                    "loan": cycle.loan.id,
                    "chair": cycle.loan.chair,
                    "station": cycle.loan.station,
                    "start": cycle.loan.start,
                    "end": cycle.loan.end,
                    "basis": cycle.attribution.basis,
                    "possible_parts": cycle.attribution.parts,
                    "possible_lots": cycle.attribution.lots,
                    "possible_lot": cycle.attribution.possible_lot,
                    "detail": cycle.attribution.detail,
                }
            )
        return rows

    def status_counts(self, kind: str) -> dict[str, int]:
        """已收足观察、等待复检、缺失批次凭证各自多少。"""
        all_cycles = self.cycles(kind)
        attributed = [cycle for cycle in all_cycles if cycle.attribution.usable]
        unresolved = self.unresolved(kind)
        return {
            "mature_cycles": len(all_cycles),
            "attributed_cycles": len(attributed),
            "inspected_cycles": sum(1 for cycle in attributed if cycle.inspected),
            "missing_inspections": sum(1 for cycle in attributed if not cycle.inspected),
            "awaiting_recheck": len(unresolved["pending"]),
            "missing_lot_evidence_episodes": len(unresolved["unresolved_episodes"]),
            "missing_lot_evidence_cycles": len(unresolved["unresolved_cycles"]),
            "unlocated_parts": len(
                {
                    location.part
                    for hold in self.ledger.holds
                    for location in self.locations(hold.id)
                    if location.status == "unlocated"
                    and self.ledger.kind_of(location.part) == kind
                }
            ),
        }

    def chair_ledger(self) -> list[dict]:
        """今天到底有哪些椅子应该暂停出借。"""
        chairs = sorted({loan.chair for loan in self.ledger.loans} | {iv.chair for iv in self.ledger.installations})
        rows = []
        for chair in chairs:
            sitting = self.sitting(chair)
            rows.append(
                {
                    "chair": chair,
                    "station": sitting.station,
                    "hold": not sitting.allowed,
                    "holds": sitting.holds,
                    "reasons": sitting.reasons,
                    "parts": sitting.parts,
                }
            )
        return rows

    def defect_evidence(self, kind: str) -> list[dict]:
        """可追溯到批次、站点与使用负荷的故障/缺陷证据。"""
        rows = []
        for episode in self.events(kind, include_pending=True):
            loan = self.ledger.loan(episode.loan_id)
            lot = self._event_lot(episode, kind)
            rows.append(
                {
                    "group": episode.group,
                    "status": episode.status,
                    "chair": episode.chair,
                    "station": loan.station,
                    "load": loan.load,
                    "household": loan.household,
                    "lot": lot,
                    "attribution": episode.attribution.basis,
                    "reassigned_from": episode.reassigned_from,
                    "excluded_lots": episode.excluded_lots,
                    "first_at": episode.first_at,
                    "records": tuple(record.id for record in episode.records),
                }
            )
        return rows

    def weekly_view(self, kind: str) -> dict[str, object]:
        """分析员每周要看的、可追溯到批次/站点/负荷的证据。"""
        rows = []
        for lot in self.ledger.lots_of_kind(kind):
            evidence = self.evidence(lot, kind)
            by_station: dict[str, dict] = {}
            loads: dict[str, dict[str, int]] = {}
            for cycle in evidence.cycles:
                bucket = by_station.setdefault(
                    cycle.loan.station, {"cycles": 0, "events": 0}
                )
                bucket["cycles"] += 1
                load = loads.setdefault(cycle.loan.station, {})
                load[cycle.loan.load] = load.get(cycle.loan.load, 0) + 1
            for episode in evidence.events:
                loan = self.ledger.loan(episode.loan_id)
                by_station.setdefault(loan.station, {"cycles": 0, "events": 0})["events"] += 1
            rows.append(
                {
                    "lot": lot,
                    "kind": kind,
                    "summary": evidence.summary(),
                    "by_station": by_station,
                    "loads_by_station": loads,
                    "next_week_denominator": self.forecast_denominator(kind, lot),
                    "assessment": self.assess(lot, kind),
                }
            )
        return {
            "as_of": self.as_of,
            "kind": kind,
            "lots": rows,
            "status": self.status_counts(kind),
            "defect_evidence": self.defect_evidence(kind),
            "gap_cycles": self.gap_cycles(kind),
            "unit_actions": [item for item in self.unit_dangers() if item["kind"] == kind],
            "slow_stations": self._slow_stations(kind),
        }
