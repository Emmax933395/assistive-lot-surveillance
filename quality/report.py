"""把分析结果整理成可读的质控与仓库视图。"""
from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Iterable

from .analysis import Analysis, PlanResult
from .model import load_ledger

CLASSIFICATION_LABEL = {
    "none": "无信号",
    "signal": "探索信号",
    "statistical": "统计证据（可要求暂缓）",
    "indeterminate": "无法判断",
}


def _p(value: float | None) -> str:
    return "—" if value is None else f"{value:.4g}"


def format_assessment(result: PlanResult) -> str:
    comparison = result.comparison
    lines = [
        f"{result.lot}（{result.kind}）：{CLASSIFICATION_LABEL.get(result.classification, result.classification)}",
        f"  观测 {comparison.exposed_n if comparison else '—'} 个可比周期，"
        f"确认事件 {comparison.exposed_k if comparison else '—'}；"
        f"对照 {comparison.control_n if comparison else '—'} 周期 / "
        f"{comparison.control_k if comparison else '—'} 事件",
        f"  分层精确 p={_p(comparison.p_value if comparison else None)}，"
        f"复看校正后 p={_p(result.adjusted_p)}",
    ]
    if result.unit_danger:
        lines.append("  单件危险（立即影响该件）：" + "，".join(item.group for item in result.unit_dangers))
    for reason in result.reasons:
        lines.append(f"  - {reason}")
    return "\n".join(lines)


def report_quality(analysis: Analysis, kind: str) -> str:
    lines = [f"质控视图（时点 {analysis.as_of}，角色 {kind}）", ""]
    for result in analysis.assess_all():
        if result.kind != kind:
            continue
        lines.append(format_assessment(result))
        lines.append("")
    scenario = analysis.scenarios(kind)
    lines.append("支持范围敏感性：")
    for item in scenario:
        summary = "；".join(
            f"{lot}={CLASSIFICATION_LABEL.get(name, name)}（{_p(p)}）"
            for lot, name in item.classifications.items()
            for p in [item.p_values.get(lot)]
        )
        marker = " ← 改变结论" if item.changes_conclusion else ""
        lines.append(f"  {item.name}：{item.description}")
        lines.append(f"    {summary}{marker}")
    return "\n".join(lines)


def report_status(analysis: Analysis, kind: str) -> str:
    counts = analysis.status_counts(kind)
    roles = {
        "mature_cycles": "已收足观察的借用周期",
        "attributed_cycles": "可归属到具体批次",
        "inspected_cycles": "已返回例检结果",
        "missing_inspections": "缺失例检结果",
        "awaiting_recheck": "等待复检的事件",
        "missing_lot_evidence_episodes": "缺失批次凭证的事件",
        "missing_lot_evidence_cycles": "缺失批次凭证的周期",
        "unlocated_parts": "无法定位的暂停部件",
    }
    lines = [f"观察状态（时点 {analysis.as_of}，角色 {kind}）"]
    for key, label in roles.items():
        lines.append(f"  {label}：{counts.get(key, 0)}")
    return "\n".join(lines)


def report_chairs(analysis: Analysis) -> str:
    rows = analysis.chair_ledger()
    paused = [row for row in rows if row["hold"]]
    lines = [
        f"仓库出借判断（时点 {analysis.as_of}）",
        f"  应暂停出借 {len(paused)} 把，可借出 {len(rows) - len(paused)} 把",
    ]
    for row in rows:
        state = "暂停" if row["hold"] else "可借出"
        parts = "，".join(f"{part}/{lot}" for part, lot in row["parts"]) or "无实际安装"
        reason = "；".join(row["reasons"]) or "无未了事项"
        lines.append(f"  {row['chair']}（{row['station']}）{state}：{parts}｜{reason}")
    return "\n".join(lines)


def report_holds(analysis: Analysis) -> str:
    lines = [f"暂停范围定位（时点 {analysis.as_of}）"]
    for hold in analysis.ledger.holds:
        locations = analysis.locations(hold.id)
        approved = analysis.locations(hold.id, at=hold.active_from)
        approved_counts: dict[str, int] = {}
        for location in approved:
            approved_counts[location.status] = approved_counts.get(location.status, 0) + 1
        counts: dict[str, int] = {}
        for location in locations:
            counts[location.status] = counts.get(location.status, 0) + 1
        lines.append(
            f"  {hold.id}（{hold.scope}:{hold.key}，自 {hold.active_from}，"
            f"通知 {hold.notified_household}）"
        )
        lines.append(f"    批准时：{approved_counts}")
        lines.append(f"    当前：{counts}")
        for location in locations:
            lines.append(
                f"    {location.part}/{location.lot} {location.status}"
                + (f" @{location.chair}" if location.chair else "")
                + (f"（{location.detail}）" if location.detail else "")
            )
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="周转辅具批次质量信号与暂停范围")
    parser.add_argument("--data", type=Path, default=None, help="交换文件目录")
    parser.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 11, 22), help="分析时点")
    parser.add_argument("--kind", choices=["foot", "frame", "all"], default="all")
    parser.add_argument(
        "--view",
        choices=["quality", "status", "chairs", "holds", "weekly", "json"],
        default="quality",
    )
    parser.add_argument("--backfill", nargs=4, metavar=("PART", "CHAIR", "FROM", "TO"))
    parser.add_argument("--swap", nargs=3, metavar=("CHAIR", "NEW_PART", "AT"))
    args = parser.parse_args(argv)

    ledger = load_ledger(args.data)
    analysis = Analysis(ledger, args.as_of)

    if args.backfill:
        part, chair, start, end = args.backfill
        impact = analysis.backfill_impact(
            part, chair, date.fromisoformat(start), date.fromisoformat(end) or None
        )
        payload = {k: v for k, v in impact.items() if k != "ledger"}
        payload["status_after"] = Analysis(impact["ledger"], analysis.as_of).status_counts(
            ledger.parts[part].kind
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0
    if args.swap:
        chair, part, at = args.swap
        impact = analysis.swap_impact(chair, part, date.fromisoformat(at))
        payload = {
            key: (value.isoformat() if isinstance(value, date) else value)
            for key, value in impact.__dict__.items()
            if key != "ledger"
        }
        payload["denominator_delta"] = impact.denominator_delta
        payload["forecast_delta"] = impact.forecast_delta
        payload["events_delta"] = impact.events_delta
        payload["projected_weekly_transfer"] = impact.projected_weekly_transfer
        payload["changed_cycles"] = impact.changed_cycles
        payload["status_after"] = Analysis(impact.ledger, analysis.as_of).status_counts(
            impact.kind
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    kinds = ["foot", "frame"] if args.kind == "all" else [args.kind]
    if args.view == "quality":
        print("\n\n".join(report_quality(analysis, kind) for kind in kinds))
    elif args.view == "status":
        print("\n\n".join(report_status(analysis, kind) for kind in kinds))
    elif args.view == "chairs":
        print(report_chairs(analysis))
    elif args.view == "holds":
        print(report_holds(analysis))
    elif args.view == "weekly":
        payload = []
        for kind in kinds:
            view = analysis.weekly_view(kind)
            view["unit_actions"] = [
                {key: value for key, value in item.items() if key != "episode"}
                for item in view["unit_actions"]
            ]
            view["lots"] = [
                {
                    **{key: value for key, value in row.items() if key != "assessment"},
                    "assessment": {
                        "classification": row["assessment"].classification,
                        "p": row["assessment"].comparison.p_value
                        if row["assessment"].comparison
                        else None,
                        "adjusted_p": row["assessment"].adjusted_p,
                        "unit_dangers": [item.group for item in row["assessment"].unit_dangers],
                    },
                }
                for row in view["lots"]
            ]
            payload.append(view)
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        payload = {
            "as_of": analysis.as_of,
            "assessments": [
                {
                    "lot": result.lot,
                    "kind": result.kind,
                    "classification": result.classification,
                    "p": result.comparison.p_value if result.comparison else None,
                    "adjusted_p": result.adjusted_p,
                    "reasons": result.reasons,
                }
                for result in analysis.assess_all()
            ],
            "chairs": analysis.chair_ledger(),
            "holds": {
                hold.id: [location.__dict__ for location in analysis.locations(hold.id)]
                for hold in ledger.holds
            },
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 0
