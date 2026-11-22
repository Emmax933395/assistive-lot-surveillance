"""分层比较与多重复看校正。

事件稀少，主检验用分层精确检验（超几何卷积）；另给出 Mantel–Haenszel
比值比和按整椅分群的置换检验，供敏感性对照。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import comb, erfc
import random
from typing import Iterable, Sequence


@dataclass(frozen=True)
class Stratum:
    """一个比较层：暴露组与非暴露组的可比周期数和事件数。"""

    label: str
    exposed_n: int
    control_n: int
    exposed_k: int
    control_k: int

    def __post_init__(self) -> None:
        for value in (self.exposed_n, self.control_n, self.exposed_k, self.control_k):
            if value < 0:
                raise ValueError("分层计数不能为负")
        if self.exposed_k > self.exposed_n or self.control_k > self.control_n:
            raise ValueError("事件数不能大于周期数")


@dataclass(frozen=True)
class Comparison:
    observed: int
    exposed_n: int
    control_n: int
    exposed_k: int
    control_k: int
    p_value: float
    odds_ratio: float | None
    cmh_chi2: float | None
    cmh_p: float | None
    strata: tuple[Stratum, ...]

    @property
    def expected(self) -> float:
        return sum(
            stratum.exposed_n * (stratum.exposed_k + stratum.control_k) / (stratum.exposed_n + stratum.control_n)
            for stratum in self.strata
            if stratum.exposed_n + stratum.control_n
        )


def _hypergeometric(n_exposed: int, n_control: int, events: int) -> dict[int, float]:
    """从两组周期中抽出给定事件数的精确分布。"""
    total = n_exposed + n_control
    if total == 0 or events == 0:
        return {0: 1.0}
    denominator = comb(total, events)
    distribution: dict[int, float] = {}
    for x in range(max(0, events - n_control), min(events, n_exposed) + 1):
        distribution[x] = comb(n_exposed, x) * comb(n_control, events - x) / denominator
    return distribution


def stratified_exact(strata: Sequence[Stratum]) -> Comparison:
    """分层精确检验，返回上侧概率。

    零假设下各层事件数服从超几何分布且相互独立，卷积得到暴露组
    事件总数的分布。上侧概率回答“暴露组是否异常偏高”。
    """
    strata = tuple(stratum for stratum in strata if stratum.exposed_n + stratum.control_n)
    if not strata:
        raise ValueError("没有可比较的分层")
    distribution: dict[int, float] = {0: 1.0}
    for stratum in strata:
        events = stratum.exposed_k + stratum.control_k
        layer = _hypergeometric(stratum.exposed_n, stratum.control_n, events)
        combined: dict[int, float] = {}
        for x, px in distribution.items():
            for y, py in layer.items():
                combined[x + y] = combined.get(x + y, 0.0) + px * py
        distribution = combined
    observed = sum(stratum.exposed_k for stratum in strata)
    p_value = sum(prob for value, prob in distribution.items() if value >= observed)
    return Comparison(
        observed=observed,
        exposed_n=sum(stratum.exposed_n for stratum in strata),
        control_n=sum(stratum.control_n for stratum in strata),
        exposed_k=sum(stratum.exposed_k for stratum in strata),
        control_k=sum(stratum.control_k for stratum in strata),
        p_value=min(1.0, p_value),
        odds_ratio=mantel_haenszel_odds_ratio(strata),
        cmh_chi2=cmh_chi2(strata),
        cmh_p=cmh_p(strata),
        strata=strata,
    )


def mantel_haenszel_odds_ratio(strata: Iterable[Stratum]) -> float | None:
    numerator = denominator = 0.0
    for stratum in strata:
        n = stratum.exposed_n + stratum.control_n
        if not n:
            continue
        a = stratum.exposed_k
        b = stratum.exposed_n - a
        c = stratum.control_k
        d = stratum.control_n - c
        numerator += a * d / n
        denominator += b * c / n
    if denominator == 0:
        return None
    return numerator / denominator


def cmh_chi2(strata: Iterable[Stratum]) -> float | None:
    deviation = variance = 0.0
    for stratum in strata:
        n = stratum.exposed_n + stratum.control_n
        if n < 2:
            continue
        events = stratum.exposed_k + stratum.control_k
        expected = stratum.exposed_n * events / n
        layer_variance = stratum.exposed_n * stratum.control_n * events * (n - events) / (n * n * (n - 1))
        deviation += stratum.exposed_k - expected
        variance += layer_variance
    if variance == 0:
        return None
    return deviation * deviation / variance


def cmh_p(strata: Iterable[Stratum]) -> float | None:
    chi2 = cmh_chi2(strata)
    if chi2 is None:
        return None
    # 单自由度卡方上侧概率。
    return erfc((chi2**0.5) / (2**0.5))


def adjusted_p(p_value: float, reviews: int) -> float:
    """同一批次跨多个复看周期的最小 Bonferroni 校正。"""
    return min(1.0, p_value * max(1, reviews))


def cluster_permutation(
    clusters: Sequence[tuple[str, bool, int, int]],
    seed: int = 20260702,
    iterations: int = 4000,
) -> float:
    """以整椅为置换单位的敏感性检验。

    clusters 每项为 (站点, 是否暴露批次, 该椅可比周期数, 该椅事件数)。
    同一把椅子的多次借出与报修高度相关，不能当作独立观察；这里在每个
    站点层内置换整椅的暴露标签，重算暴露组事件总数。
    """
    if not clusters:
        raise ValueError("没有可置换的整椅")
    observed = sum(events for _, exposed, _, events in clusters if exposed)
    rng = random.Random(seed)
    by_station: dict[str, list[tuple[bool, int]]] = {}
    for station, exposed, cycles, events in clusters:
        by_station.setdefault(station, []).append((exposed, events))
    exceed = 0
    for _ in range(iterations):
        statistic = 0
        for station, members in by_station.items():
            labels = [exposed for exposed, _ in members]
            rng.shuffle(labels)
            statistic += sum(
                events for label, (_, events) in zip(labels, members) if label
            )
        if statistic >= observed:
            exceed += 1
    return (exceed + 1) / (iterations + 1)
