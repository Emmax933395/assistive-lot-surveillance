"""资料装载、安装时间线与报修合并。

时间区间统一按左闭右开处理；空结束日期表示尚无结束凭证。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Iterable

from inspect_records import DATA, read_collection

DATE_MAX = date.max
OPEN = None


def parse_date(value: str) -> date | None:
    """空串表示日期缺失。"""
    return date.fromisoformat(value) if value else None


def covers(start: date, end: date | None, at: date) -> bool:
    """安装或借用区间是否覆盖某日（左闭右开）。"""
    return start <= at and (end is None or at < end)


def span_covers(start: date, end: date | None, span_start: date, span_end: date) -> bool:
    """区间是否完整覆盖另一区间。"""
    return start <= span_start and (end is None or end >= span_end)


def overlaps(start: date, end: date | None, span_start: date, span_end: date) -> bool:
    """两段区间是否相交。"""
    return start < span_end and (end is None or end > span_start)


@dataclass(frozen=True)
class Part:
    part: str
    kind: str
    lot: str


@dataclass(frozen=True)
class Installation:
    id: str
    chair: str
    part: str
    valid_from: date
    valid_to: date | None
    evidence: str

    @property
    def confirmed(self) -> bool:
        return self.evidence == "confirmed"


@dataclass(frozen=True)
class Loan:
    id: str
    chair: str
    station: str
    household: str
    start: date
    end: date | None
    load: str


@dataclass(frozen=True)
class Inspection:
    id: str
    loan: str
    at: date
    finding: str
    reason: str

    @property
    def is_recheck(self) -> bool:
        return self.reason == "recheck"

    @property
    def passed(self) -> bool:
        return self.finding == "intact"


@dataclass(frozen=True)
class Repair:
    id: str
    loan: str
    repeat_group: str
    symptom: str
    confirmed_kind: str
    at: date
    status: str


@dataclass(frozen=True)
class Hold:
    id: str
    scope: str
    key: str
    affected_part: str
    notified_household: str
    active_from: date


@dataclass(frozen=True)
class Plan:
    id: str
    followup_days: int
    min_supported: int
    review_limit: int
    false_alarm_budget: float
    unit_action: str


@dataclass(frozen=True)
class Attribution:
    """某段使用期间可归属于哪些采购批次。"""

    basis: str  # attested / partial / ambiguous / candidate / unrecorded
    parts: tuple[str, ...] = ()
    lots: tuple[str, ...] = ()
    detail: str = ""

    @property
    def lot(self) -> str | None:
        """仅当整段使用期都有确认安装凭证时给出批次。"""
        if self.basis == "attested" and len(self.lots) == 1:
            return self.lots[0]
        return None

    @property
    def possible_lot(self) -> str | None:
        """空档推断出的单一可能批次；不能当作已确认凭证。"""
        if self.basis in {"possible", "candidate"} and len(self.lots) == 1:
            return self.lots[0]
        return None

    @property
    def usable(self) -> bool:
        return self.basis == "attested"


@dataclass
class Episode:
    """同一问题的连续报修，按质控关联号合并。"""

    group: str
    records: tuple[Repair, ...]
    loan_id: str
    chair: str
    station: str
    household: str
    kind: str | None
    status: str
    first_at: date
    attribution: Attribution
    reassigned_from: tuple[str, ...] = ()
    excluded_lots: tuple[str, ...] = ()
    loan_open: bool = False

    @property
    def confirmed_kind(self) -> str | None:
        return self.kind


class Ledger:
    """全部交换资料的只读视图。"""

    def __init__(
        self,
        parts: Iterable[Part],
        installations: Iterable[Installation],
        loans: Iterable[Loan],
        inspections: Iterable[Inspection],
        repairs: Iterable[Repair],
        holds: Iterable[Hold],
        plan: Plan,
    ):
        self.parts = {item.part: item for item in parts}
        self.installations = list(installations)
        self.loans = list(loans)
        self.inspections = list(inspections)
        self.repairs = list(repairs)
        self.holds = list(holds)
        self.plan = plan
        self._index()

    # ------------------------------------------------------------------ 索引
    def _index(self) -> None:
        self._by_chair_kind: dict[tuple[str, str], list[Installation]] = {}
        self._by_part: dict[str, list[Installation]] = {}
        for item in self.installations:
            kind = self.parts[item.part].kind
            self._by_chair_kind.setdefault((item.chair, kind), []).append(item)
            self._by_part.setdefault(item.part, []).append(item)
        for values in self._by_chair_kind.values():
            values.sort(key=lambda iv: iv.valid_from)
        for values in self._by_part.values():
            values.sort(key=lambda iv: iv.valid_from)
        self._loans_by_chair: dict[str, list[Loan]] = {}
        self._loans_by_id: dict[str, Loan] = {}
        for loan in self.loans:
            self._loans_by_chair.setdefault(loan.chair, []).append(loan)
            self._loans_by_id[loan.id] = loan
        for values in self._loans_by_chair.values():
            values.sort(key=lambda loan: loan.start)
        self._insp_by_loan: dict[str, list[Inspection]] = {}
        for item in self.inspections:
            self._insp_by_loan.setdefault(item.loan, []).append(item)
        for values in self._insp_by_loan.values():
            values.sort(key=lambda item: item.at)
        self._repairs_by_group: dict[str, list[Repair]] = {}
        for item in self.repairs:
            self._repairs_by_group.setdefault(item.repeat_group, []).append(item)
        for values in self._repairs_by_group.values():
            values.sort(key=lambda item: (item.at, item.id))
        self._invalid_candidates = self._find_invalid_candidates()
        self._episodes: list[Episode] | None = None

    def _find_invalid_candidates(self) -> set[str]:
        """同一部件若已在别处有确认安装，候选安装不能作为归属凭证。"""
        invalid: set[str] = set()
        confirmed = [item for item in self.installations if item.confirmed]
        for cand in self.installations:
            if cand.confirmed:
                continue
            end = cand.valid_to or DATE_MAX
            for real in confirmed:
                if not overlaps(real.valid_from, real.valid_to, cand.valid_from, end):
                    continue
                if real.part == cand.part and real.chair != cand.chair:
                    invalid.add(cand.id)
                elif real.chair == cand.chair and self.parts[real.part].kind == self.parts[cand.part].kind:
                    invalid.add(cand.id)
        return invalid

    # ------------------------------------------------------------------ 查询
    def kind_of(self, part: str) -> str:
        return self.parts[part].kind

    def lot_of(self, part: str) -> str:
        return self.parts[part].lot

    def parts_of_kind(self, kind: str) -> list[Part]:
        return [item for item in self.parts.values() if item.kind == kind]

    def lots_of_kind(self, kind: str) -> list[str]:
        return sorted({item.lot for item in self.parts.values() if item.kind == kind})

    def part_installations(self, part: str, confirmed_only: bool = True) -> list[Installation]:
        values = self._by_part.get(part, [])
        return [item for item in values if item.confirmed or not confirmed_only]

    def chair_installations(self, chair: str, kind: str, confirmed_only: bool = True) -> list[Installation]:
        values = self._by_chair_kind.get((chair, kind), [])
        return [item for item in values if item.confirmed or not confirmed_only]

    def candidate_is_valid(self, installation: Installation) -> bool:
        return installation.evidence == "candidate" and installation.id not in self._invalid_candidates

    def loan(self, loan_id: str) -> Loan:
        return self._loans_by_id[loan_id]

    def loans_of_chair(self, chair: str) -> list[Loan]:
        return list(self._loans_by_chair.get(chair, []))

    def inspections_of_loan(self, loan_id: str) -> list[Inspection]:
        return list(self._insp_by_loan.get(loan_id, []))

    def loans_at(self, chair: str, at: date) -> list[Loan]:
        """某日覆盖该整椅的全部借用记录（正常应至多一条）。"""
        return [loan for loan in self.loans_of_chair(chair) if covers(loan.start, loan.end, at)]

    def chair_station(self, chair: str, at: date) -> str:
        """整椅最近一次登记承接站点。"""
        prior = [loan for loan in self.loans_of_chair(chair) if loan.start <= at]
        if prior:
            return prior[-1].station
        future = self.loans_of_chair(chair)
        return future[0].station if future else ""

    # -------------------------------------------------------------- 安装归属
    def attribution(self, chair: str, kind: str, start: date, end: date | None) -> Attribution:
        """整段在借期间实际安装的部件归属。

        完整覆盖时才记为批次凭证；只有一个批次部分覆盖时记为部分凭证；
        覆盖期内出现多个批次则视为归属不明。
        """
        end = end or DATE_MAX
        confirmed = self.chair_installations(chair, kind)
        full = [iv for iv in confirmed if span_covers(iv.valid_from, iv.valid_to, start, end)]
        lots = sorted({self.lot_of(iv.part) for iv in full})
        if len(lots) == 1:
            return Attribution("attested", tuple(iv.part for iv in full), tuple(lots))
        if len(lots) > 1:
            return Attribution("ambiguous", tuple(iv.part for iv in full), tuple(lots), "在借期内换过不同批次")
        overlapped = [iv for iv in confirmed if overlaps(iv.valid_from, iv.valid_to, start, end)]
        lots = sorted({self.lot_of(iv.part) for iv in overlapped})
        if len(lots) == 1:
            gap = any(iv.valid_from > start or (iv.valid_to is not None and iv.valid_to < end) for iv in overlapped)
            return Attribution(
                "partial",
                tuple(iv.part for iv in overlapped),
                tuple(lots),
                "部分在借期无安装凭证" if gap else "",
            )
        if len(lots) > 1:
            return Attribution("ambiguous", tuple(iv.part for iv in overlapped), tuple(lots), "在借期内换过不同批次")
        candidates = [
            iv
            for iv in self.chair_installations(chair, kind, confirmed_only=False)
            if iv.evidence == "candidate" and self.candidate_is_valid(iv) and span_covers(iv.valid_from, iv.valid_to, start, end)
        ]
        lots = sorted({self.lot_of(iv.part) for iv in candidates})
        if len(lots) == 1:
            return Attribution("candidate", tuple(iv.part for iv in candidates), tuple(lots), "仅有候选安装")
        # 空档内既无确认也无候选：记录“可能所在”，不作为批次凭证。
        free = self.unaccounted_parts(kind, start, end)
        free_lots = sorted({self.lot_of(part) for part in free})
        if len(free_lots) == 1:
            return Attribution("possible", tuple(free), tuple(free_lots), "按空档内未登记部件推断")
        if free_lots:
            return Attribution("ambiguous", tuple(free), tuple(free_lots), "空档内可能来自多个批次")
        return Attribution("unrecorded", (), (), "查无完整安装记录")

    def unaccounted_parts(self, kind: str, start: date, end: date | None) -> list[str]:
        """整段期间既没有确认安装、也没有有效候选安装的部件。"""
        end = end or DATE_MAX
        free = []
        for part in self.parts_of_kind(kind):
            installations = self.part_installations(part.part, confirmed_only=False)
            busy = any(
                overlaps(item.valid_from, item.valid_to, start, end)
                for item in installations
                if item.confirmed or self.candidate_is_valid(item)
            )
            if not busy:
                free.append(part.part)
        return sorted(free)

    def attribution_at(self, chair: str, kind: str, at: date) -> Attribution:
        """某日实际安装的部件归属。"""
        confirmed = [iv for iv in self.chair_installations(chair, kind) if covers(iv.valid_from, iv.valid_to, at)]
        lots = sorted({self.lot_of(iv.part) for iv in confirmed})
        if len(lots) == 1:
            return Attribution("attested", tuple(iv.part for iv in confirmed), tuple(lots))
        if len(lots) > 1:
            return Attribution("ambiguous", tuple(iv.part for iv in confirmed), tuple(lots), "同时有多件安装记录")
        candidates = [
            iv
            for iv in self.chair_installations(chair, kind, confirmed_only=False)
            if iv.evidence == "candidate" and self.candidate_is_valid(iv) and covers(iv.valid_from, iv.valid_to, at)
        ]
        lots = sorted({self.lot_of(iv.part) for iv in candidates})
        if len(lots) == 1:
            return Attribution("candidate", tuple(iv.part for iv in candidates), tuple(lots), "仅有候选安装")
        return Attribution("unrecorded", (), (), "查无安装记录")

    # ------------------------------------------------------------------ 报修
    def episodes(self) -> list[Episode]:
        if self._episodes is not None:
            return list(self._episodes)
        episodes: list[Episode] = []
        for group, records in sorted(self._repairs_by_group.items()):
            records = sorted(records, key=lambda item: (item.at, item.id))
            first = records[0]
            loan = self.loan(first.loan)
            confirmed = [item for item in records if item.status in {"confirmed", "unit_danger"}]
            pending = [item for item in records if item.status == "pending"]
            determining = confirmed or pending or records
            # 后续检验确认了另一组件时，以最后确认的组件为准；
            # 归属取整段在借期实际安装的部件，而不是报修当天的安装。
            determining = determining[-1]
            kind = determining.confirmed_kind
            reassigned = tuple(sorted({item.confirmed_kind for item in records} - {kind}))
            if any(item.status == "unit_danger" for item in records):
                status = "unit_danger"
            elif confirmed:
                status = "confirmed"
            else:
                status = "pending"
            attribution = (
                self.attribution(loan.chair, kind, loan.start, loan.end)
                if kind
                else Attribution("unrecorded")
            )
            # 重新归因时，先前落在旧组件批次上的证据要移出。
            excluded: list[str] = []
            for other in reassigned:
                prior = self.attribution(loan.chair, other, loan.start, loan.end)
                excluded.extend(prior.lots)
            episodes.append(
                Episode(
                    group=group,
                    records=tuple(records),
                    loan_id=loan.id,
                    chair=loan.chair,
                    station=loan.station,
                    household=loan.household,
                    kind=kind,
                    status=status,
                    first_at=first.at,
                    attribution=attribution,
                    reassigned_from=reassigned,
                    excluded_lots=tuple(sorted(set(excluded))),
                    loan_open=loan.end is None,
                )
            )
        self._episodes = episodes
        return list(episodes)

    # -------------------------------------------------------------- 派生账本
    def add_installation(
        self,
        part: str,
        chair: str,
        valid_from: date,
        valid_to: date | None = None,
        evidence: str = "confirmed",
    ) -> "Ledger":
        """补录安装记录，返回新账本（原账本不变）。"""
        taken = {item.id for item in self.installations}
        number = 1
        while f"BF-{number}" in taken:
            number += 1
        extra = Installation(f"BF-{number}", chair, part, valid_from, valid_to, evidence)
        return Ledger(
            self.parts.values(),
            self.installations + [extra],
            self.loans,
            self.inspections,
            self.repairs,
            self.holds,
            self.plan,
        )

    def swap_part(self, chair: str, new_part: str, at: date, kind: str | None = None) -> "Ledger":
        """把一只新部件装到整椅上，原部件在换件日退出；返回新账本。"""
        kind = kind or self.parts[new_part].kind
        current = [iv for iv in self.chair_installations(chair, kind) if covers(iv.valid_from, iv.valid_to, at)]
        installations: list[Installation] = []
        for item in self.installations:
            replaced = (
                current
                and item.id == current[-1].id
                and (item.valid_to is None or item.valid_to > at)
            )
            donor = item.part == new_part and item.confirmed and covers(item.valid_from, item.valid_to, at)
            if replaced or donor:
                installations.append(replace(item, valid_to=at))
            else:
                installations.append(item)
        taken = {item.id for item in installations}
        number = 1
        while f"SW-{number}" in taken:
            number += 1
        installations.append(Installation(f"SW-{number}", chair, new_part, at, None, "confirmed"))
        # 只结束换件当日正在进行的借用；尚未开始的未来借用不受影响。
        active = [
            loan
            for loan in self.loans
            if loan.chair == chair
            and covers(loan.start, loan.end, at)
        ]
        loans = [
            replace(loan, end=at) if loan.id in {item.id for item in active} else loan
            for loan in self.loans
        ]
        ledger = Ledger(
            self.parts.values(),
            installations,
            loans,
            self.inspections,
            self.repairs,
            self.holds,
            self.plan,
        )
        ledger._swap_note = {  # type: ignore[attr-defined]
            "chair": chair,
            "new_part": new_part,
            "kind": kind,
            "at": at,
            "removed": tuple(iv.part for iv in current),
            "closed_loans": tuple(loan.id for loan in active),
            "from_lots": tuple(sorted({self.parts[iv.part].lot for iv in current})),
            "to_lot": self.parts[new_part].lot,
        }
        return ledger

    @property
    def swap_note(self) -> dict | None:
        return getattr(self, "_swap_note", None)


def load_ledger(directory: str | Path | None = None) -> Ledger:
    """从交换文件装载账本。"""
    directory = Path(directory) if directory else DATA

    def rows(name: str) -> list[dict]:
        return read_collection(name, directory)[0]

    parts = [Part(**{k: row[k] for k in ("part", "kind", "lot")}) for row in rows("parts")]
    installations = [
        Installation(
            row["id"],
            row["chair"],
            row["part"],
            parse_date(row["valid_from"]),
            parse_date(row["valid_to"]),
            row["evidence"],
        )
        for row in rows("installations")
    ]
    loans = [
        Loan(
            row["id"],
            row["chair"],
            row["station"],
            row["household"],
            parse_date(row["start"]),
            parse_date(row["end"]),
            row["load"],
        )
        for row in rows("loans")
    ]
    inspections = [
        Inspection(row["id"], row["loan"], parse_date(row["at"]), row["finding"], row["reason"])
        for row in rows("inspection")
    ]
    repairs = [
        Repair(
            row["id"],
            row["loan"],
            row["repeat_group"],
            row["symptom"],
            row["confirmed_kind"],
            parse_date(row["at"]),
            row["status"],
        )
        for row in rows("repair")
    ]
    holds = [
        Hold(
            row["id"],
            row["scope"],
            row["key"],
            row["affected_part"],
            row["notified_household"],
            parse_date(row["active_from"]),
        )
        for row in rows("holds")
    ]
    plan_row = rows("quality_plan")[0]
    plan = Plan(
        plan_row["id"],
        int(plan_row["followup_days"]),
        int(plan_row["min_supported"]),
        int(plan_row["review_limit"]),
        float(plan_row["false_alarm_budget"]),
        plan_row["unit_action"],
    )
    return Ledger(parts, installations, loans, inspections, repairs, holds, plan)

