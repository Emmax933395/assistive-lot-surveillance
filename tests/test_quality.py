"""批次归属、报修合并、暴露口径与暂停范围的业务规则测试。"""
from __future__ import annotations

from datetime import date

import unittest

from quality import Analysis, load_ledger
from quality.model import (
    Hold,
    Installation,
    Inspection,
    Ledger,
    Loan,
    Part,
    Plan,
    Repair,
)

AS_OF = date(2026, 11, 22)


def make_ledger(
    parts,
    installations,
    loans,
    inspections=(),
    repairs=(),
    holds=(),
    plan=None,
):
    return Ledger(
        parts,
        installations,
        loans,
        inspections,
        repairs,
        holds,
        plan
        or Plan("QA", followup_days=14, min_supported=4, review_limit=4, false_alarm_budget=0.05, unit_action="hold"),
    )


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.parts = [
            Part("H1", "foot", "L-OLD"),
            Part("H2", "foot", "L-NEW"),
            Part("F1", "frame", "F-1"),
        ]
        self.installs = [
            Installation("a", "C1", "H1", date(2026, 1, 1), date(2026, 3, 1), "confirmed"),
            Installation("b", "C1", "H2", date(2026, 3, 1), None, "confirmed"),
            Installation("c", "C1", "F1", date(2026, 1, 1), None, "confirmed"),
        ]
        self.loans = [
            Loan("B1", "C1", "S1", "FAM1", date(2026, 2, 1), date(2026, 2, 10), "normal"),
            Loan("B2", "C1", "S1", "FAM2", date(2026, 3, 5), date(2026, 3, 10), "normal"),
        ]
        self.base = make_ledger(self.parts, self.installs, self.loans)

    def test_attribution_uses_installed_part_not_purchase_time(self):
        self.assertEqual(self.base.attribution("C1", "foot", date(2026, 2, 1), date(2026, 2, 10)).lot, "L-OLD")
        self.assertEqual(self.base.attribution("C1", "foot", date(2026, 3, 5), date(2026, 3, 10)).lot, "L-NEW")

    def test_purchase_lot_alone_is_not_enough(self):
        parts = [Part("H1", "foot", "L-OLD"), Part("H2", "foot", "L-OLD")]
        ledger = make_ledger(parts, [self.installs[0]], self.loans)
        attribution = ledger.attribution("C1", "foot", date(2026, 3, 5), date(2026, 3, 10))
        self.assertFalse(attribution.usable)
        self.assertIsNone(attribution.lot)
        self.assertEqual(attribution.basis, "possible")
        self.assertEqual(attribution.possible_lot, "L-OLD")

    def test_gap_window_keeps_possible_chair_and_time(self):
        # 整段借用期没有完整安装记录，但 H2 当时也没有登记在别处。
        ledger = make_ledger(
            self.parts,
            [Installation("a", "C1", "H1", date(2026, 1, 1), date(2026, 2, 15), "confirmed"),
             Installation("c", "C1", "F1", date(2026, 1, 1), None, "confirmed")],
            self.loans,
        )
        attribution = ledger.attribution("C1", "foot", date(2026, 3, 5), date(2026, 3, 10))
        self.assertEqual(attribution.basis, "ambiguous")
        self.assertIn("H2", attribution.parts)
        self.assertIsNone(attribution.lot)

    def test_part_swap_creates_break_in_installation(self):
        attribution = self.base.attribution("C1", "foot", date(2026, 2, 20), date(2026, 3, 5))
        self.assertFalse(attribution.usable)

    def test_invalid_candidate_is_not_evidence(self):
        parts = [Part("H1", "foot", "L-A"), Part("H9", "foot", "L-B"), Part("H8", "foot", "L-A")]
        installs = [
            Installation("real", "C9", "H9", date(2026, 1, 1), None, "confirmed"),
            Installation("cand", "C3", "H9", date(2026, 1, 1), None, "candidate"),
            Installation("other", "C8", "H8", date(2026, 1, 1), None, "confirmed"),
        ]
        loans = [Loan("B1", "C3", "S1", "FAM", date(2026, 2, 1), date(2026, 2, 5), "normal")]
        ledger = make_ledger(parts, installs, loans)
        self.assertFalse(ledger.candidate_is_valid(installs[1]))
        attribution = ledger.attribution("C3", "foot", date(2026, 2, 1), date(2026, 2, 5))
        self.assertFalse(attribution.usable)
        self.assertEqual(attribution.basis, "possible")


class EpisodeTests(unittest.TestCase):
    def setUp(self):
        self.parts = [
            Part("H1", "foot", "L-FOOT"),
            Part("F1", "frame", "F-FRAME"),
        ]
        installs = [
            Installation("a", "C1", "H1", date(2026, 1, 1), None, "confirmed"),
            Installation("b", "C1", "F1", date(2026, 1, 1), None, "confirmed"),
        ]
        loans = [Loan("B1", "C1", "S1", "FAM", date(2026, 2, 1), date(2026, 2, 10), "normal")]
        repairs = [
            Repair("R1", "B1", "G1", "loose", "foot", date(2026, 2, 11), "confirmed"),
            Repair("R2", "B1", "G1", "loose", "foot", date(2026, 2, 15), "confirmed"),
        ]
        self.ledger = make_ledger(self.parts, installs, loans, repairs=repairs)

    def test_repeat_group_counts_once(self):
        episodes = self.ledger.episodes()
        self.assertEqual(len(episodes), 1)
        self.assertEqual(len(episodes[0].records), 2)

    def test_reassigned_component_moves_evidence(self):
        repairs = [
            Repair("R1", "B1", "G1", "loose", "foot", date(2026, 2, 11), "confirmed"),
            Repair("R2", "B1", "G1", "loose", "frame", date(2026, 2, 15), "confirmed"),
        ]
        ledger = make_ledger(self.parts, self.ledger.installations, self.ledger.loans, repairs=repairs)
        episode = ledger.episodes()[0]
        self.assertEqual(episode.kind, "frame")
        self.assertIn("foot", episode.reassigned_from)
        self.assertIn("L-FOOT", episode.excluded_lots)


class ExposureTests(unittest.TestCase):
    def _ledger(self):
        parts = [Part("H1", "foot", "L-A"), Part("H2", "foot", "L-B")]
        installs = [
            Installation("a", "C1", "H1", date(2026, 1, 1), None, "confirmed"),
            Installation("b", "C2", "H2", date(2026, 1, 1), None, "confirmed"),
        ]
        loans = [
            Loan("A1", "C1", "S1", "F1", date(2026, 2, 1), date(2026, 2, 5), "normal"),
            Loan("A2", "C1", "S1", "F2", date(2026, 2, 10), None, "normal"),
            Loan("B1", "C2", "S1", "F3", date(2026, 2, 1), date(2026, 2, 5), "normal"),
        ]
        inspections = [
            Inspection("I1", "A1", date(2026, 2, 6), "loose", "routine"),
            Inspection("I2", "B1", date(2026, 2, 6), "intact", "routine"),
        ]
        repairs = [Repair("R1", "A1", "G1", "loose", "foot", date(2026, 2, 7), "confirmed")]
        return make_ledger(parts, installs, loans, inspections=inspections, repairs=repairs)

    def test_open_loan_is_not_in_denominator(self):
        analysis = Analysis(self._ledger(), date(2026, 3, 1))
        evidence = analysis.evidence("L-A", "foot")
        self.assertEqual(evidence.mature_cycles, 1)
        self.assertEqual(evidence.event_count, 1)

    def test_missing_inspection_stays_in_denominator(self):
        ledger = self._ledger()
        ledger.inspections = [item for item in ledger.inspections if item.loan != "B1"]
        ledger._index()
        analysis = Analysis(ledger, date(2026, 3, 1))
        evidence = analysis.evidence("L-B", "foot")
        self.assertEqual(evidence.mature_cycles, 1)
        self.assertEqual(evidence.inspected_count, 0)
        self.assertEqual(evidence.missing_inspections, 1)

    def test_slow_station_not_more_reliable(self):
        analysis = Analysis(self._ledger(), date(2026, 3, 1))
        stations = {row["station"]: row for row in analysis._slow_stations("foot")}
        self.assertEqual(stations["S1"]["missing_inspections" if "missing_inspections" in stations["S1"] else "coverage"], 1.0)


class HoldTests(unittest.TestCase):
    def setUp(self):
        parts = [
            Part("H1", "foot", "L-A"),
            Part("H2", "foot", "L-A"),
            Part("F1", "frame", "F-1"),
            Part("H9", "foot", "L-B"),
        ]
        installs = [
            Installation("a", "C1", "H1", date(2026, 1, 1), None, "confirmed"),
            Installation("b", "C1", "F1", date(2026, 1, 1), None, "confirmed"),
            Installation("c", "C2", "H9", date(2026, 1, 1), None, "confirmed"),
        ]
        loans = [
            Loan("B1", "C1", "S1", "FAM1", date(2026, 2, 1), date(2026, 2, 10), "normal"),
            Loan("B2", "C2", "S1", "FAM2", date(2026, 2, 1), date(2026, 2, 10), "normal"),
        ]
        holds = [
            Hold("HOLD1", "lot", "L-A", "H1", "FAM1", date(2026, 2, 12)),
            Hold("HOLD2", "chair", "C1", "F1", "FAM1", date(2026, 2, 13)),
        ]
        self.ledger = make_ledger(parts, installs, loans, holds=holds)
        self.analysis = Analysis(self.ledger, date(2026, 11, 1))

    def test_lot_hold_lists_unlocated_and_on_loan(self):
        locations = {item.part: item.status for item in self.analysis.locations("HOLD1")}
        self.assertEqual(locations["H2"], "unlocated")
        self.assertEqual(locations["H1"], "in_stock")

    def test_other_hold_does_not_release_chair(self):
        result = self.analysis.release_hold("HOLD1")
        self.assertIn("C1", result["chairs_still_held_by_other_scope"])

    def test_unlocated_part_blocks_release(self):
        result = self.analysis.release_hold("HOLD1")
        blocked = {item["part"]: item["reason"] for item in result["blocked"]}
        self.assertIn("H2", blocked)
        self.assertIn("H1", result["releasable"])


class SwapTests(unittest.TestCase):
    def test_swap_changes_denominator_for_next_week(self):
        parts = [Part("H1", "foot", "L-A"), Part("H2", "foot", "L-B")]
        installs = [Installation("a", "C1", "H1", date(2026, 1, 1), None, "confirmed")]
        loans = [
            Loan("B1", "C1", "S1", "FAM1", date(2026, 2, 1), date(2026, 2, 5), "normal"),
            Loan("B2", "C1", "S1", "FAM2", date(2026, 3, 1), None, "normal"),
        ]
        ledger = make_ledger(parts, installs, loans)
        analysis = Analysis(ledger, date(2026, 4, 1))
        impact = analysis.swap_impact("C1", "H2", date(2026, 3, 20))
        self.assertEqual(impact.removed, ("H1",))
        self.assertEqual(impact.closed_loans, ("B2",))
        # 换件当天的借用按换件日闭卷，新批次不计入换件前的旧周期。
        self.assertEqual(impact.denominator_delta["L-A"], 0)
        self.assertEqual(impact.denominator_delta["L-B"], 0)
        after = Analysis(impact.ledger, date(2026, 4, 1))
        attribution = after.ledger.attribution("C1", "foot", date(2026, 3, 1), date(2026, 3, 20))
        self.assertEqual(attribution.basis, "attested")
        self.assertEqual(attribution.lot, "L-A")
        next_week = after.cycles("foot")
        self.assertTrue(all(cycle.loan.end != date(2026, 3, 20) or cycle.lot == "L-A" for cycle in next_week))


class StatisticsTests(unittest.TestCase):
    def test_stratified_result_is_reproducible_and_stratified(self):
        analysis = Analysis(load_ledger(), AS_OF)
        first = analysis.compare("L-A", "foot")
        second = analysis.compare("L-A", "foot")
        self.assertEqual(first.p_value, second.p_value)
        self.assertTrue(any(stratum.exposed_n for stratum in first.strata))
        self.assertEqual(len(first.strata), 3)

    def test_frames_not_comparable_across_stations(self):
        analysis = Analysis(load_ledger(), AS_OF)
        comparison = analysis.comparability("F-X", "frame")
        self.assertFalse(comparison.comparable)
        self.assertEqual(analysis.assess("F-X", "frame").classification, "indeterminate")

    def test_unit_danger_acts_despite_weak_batch_evidence(self):
        analysis = Analysis(load_ledger(), AS_OF)
        result = analysis.assess("F-Y", "frame")
        # 整批证据不可比，但单件危险独立成立。
        self.assertEqual(result.classification, "indeterminate")
        self.assertTrue(result.unit_danger)
        self.assertEqual(result.unit_dangers[0].group, "R-danger")
        chair = analysis.sitting("C02")
        self.assertFalse(chair.allowed)
        self.assertTrue(any("单件危险" in reason for reason in chair.reasons))


class RealDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.analysis = Analysis(load_ledger(), AS_OF)

    def test_repeat_group_is_one_event(self):
        episodes = [episode for episode in self.analysis.episodes if episode.group == "R-B01-4"]
        self.assertEqual(len(episodes), 1)
        self.assertGreater(len(episodes[0].records), 1)

    def test_pending_scenario_changes_lot_a_conclusion(self):
        scenarios = {item.name: item for item in self.analysis.scenarios("foot")}
        self.assertFalse(scenarios["primary"].changes_conclusion)
        self.assertTrue(scenarios["include_pending"].changes_conclusion)
        self.assertEqual(scenarios["primary"].classifications["L-A"], "signal")
        self.assertEqual(scenarios["include_pending"].classifications["L-A"], "statistical")

    def test_cluster_scenario_present(self):
        scenarios = {item.name: item for item in self.analysis.scenarios("foot")}
        self.assertIn("cluster", scenarios)
        self.assertIn("station_load", scenarios)
        self.assertIsNotNone(scenarios["cluster"].p_values["L-A"])

    def test_swap_adopts_current_parts_rule(self):
        impact = self.analysis.swap_impact("C02", "H20", date(2026, 6, 26))
        self.assertEqual(impact.removed, ("H18",))
        self.assertEqual(impact.installed, "H20")
        # 旧批次 L-B 让出一只脚垫，新批次 L-C 接收；仍被 H2 暂停，不能借出。
        self.assertEqual(impact.denominator_delta.get("L-C"), -1)
        self.assertEqual(impact.denominator_delta.get("L-B"), 1)
        self.assertIn("H2", impact.holds_after)
        donor = [item for item in impact.changed_cycles if item["donor_side"]]
        self.assertTrue(donor)
        self.assertFalse(Analysis(impact.ledger, date(2026, 7, 2)).sitting("C02").allowed)

    def test_swap_releasing_lot_hold_is_reported(self):
        impact = self.analysis.swap_impact("C05", "H20", date(2026, 6, 26))
        self.assertIn("H1", impact.holds_before)
        self.assertNotIn("H1", impact.holds_after)
        self.assertIn("H1", impact.released_holds)
        self.assertIn("FAM05-0", impact.notifications)

    def test_backfill_changes_location_and_signal(self):
        impact = self.analysis.backfill_impact("H02", "C03", date(2026, 5, 4), date(2026, 6, 24))
        changed = {item["part"]: item for item in impact["location_changes"]}
        self.assertEqual(changed["H02"]["after"], "off_chair")
        self.assertTrue(
            any(item["p_before"] != item["p_after"] for item in impact["assessment_changes"])
        )
        self.assertTrue(impact["notifications_to_follow_up"])

    def test_hold_scope_details(self):
        counts = self.analysis.status_counts("foot")
        self.assertGreater(counts["missing_inspections"], 0)
        self.assertGreater(counts["awaiting_recheck"], 0)
        self.assertGreater(counts["missing_lot_evidence_cycles"], 0)

    def test_approval_time_snapshot_differs_from_now(self):
        early = Analysis(load_ledger(), date(2026, 6, 26))
        approved = {item.part: item.status for item in early.locations("H1", at=date(2026, 6, 20))}
        now = {item.part: item.status for item in early.locations("H1")}
        self.assertEqual(approved["H07"], "in_stock")
        self.assertEqual(now["H07"], "on_loan")


if __name__ == "__main__":
    unittest.main()
