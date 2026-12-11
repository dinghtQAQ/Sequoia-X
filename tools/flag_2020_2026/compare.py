#!/usr/bin/env python3
"""Run the frozen FLAG comparison variants from one market input.

Every variant starts from a fresh 100,000 CNY continuous account.  The
2020-01-02 account window is separate from any 2019 preheat bars used by
signals and target history.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import replay  # noqa: E402

from sequoia_x.research.flag_entry_diagnostics import compare_flag_rankings  # noqa: E402

RANK = "flag_consolidation_10d_asc"
CODE = "symbol_order"
LOWER_TARGET_SCALE = Decimal("0.8")
H2_OPENING_FILL_BASIS = "open_known"
H2_COMPARISON_VERSION = (
    "flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict"
)
FAIR_BASELINE_COMPARISON_VERSION = "none-descriptive-baseline"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


VARIANTS = (
    {
        "name": "open_baseline",
        "role": "original_reproduction",
        "target_matching": "open_only",
        "opening_fill_basis": "daily_range",
        "day30_reduce": False,
        "require_up_close": False,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": "flag-rebound-close-v2+flag_consolidation_10d_asc+open_baseline",
    },
    {
        "name": "day_strict",
        "role": "fair_baseline",
        "target_matching": "day_strict",
        "day30_reduce": False,
        "require_up_close": False,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": "flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict",
    },
    {
        "name": "day_strict_reduce",
        "role": "component",
        "target_matching": "day_strict",
        "day30_reduce": True,
        "require_up_close": False,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": (
            "flag-rebound-close-v2+flag_consolidation_10d_asc+"
            "day_strict+day30_reduce"
        ),
    },
    {
        "name": "day_strict_up",
        "role": "component",
        "target_matching": "day_strict",
        "day30_reduce": False,
        "require_up_close": True,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": "flag-rebound-close-v2+flag_consolidation_10d_asc+day_strict+up_close",
    },
    {
        "name": "day_strict_reduce_up",
        "role": "main_candidate",
        "target_matching": "day_strict",
        "day30_reduce": True,
        "require_up_close": True,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": (
            "flag-rebound-close-v2+flag_consolidation_10d_asc+"
            "day_strict+day30_reduce+up_close"
        ),
    },
    {
        "name": "day_strict_code",
        "role": "ranking_control",
        "target_matching": "day_strict",
        "day30_reduce": False,
        "require_up_close": False,
        "selection": CODE,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": "flag-rebound-close-v2+symbol_order+day_strict",
    },
    {
        "name": "day_strict_reduce_up_code",
        "role": "ranking_control",
        "target_matching": "day_strict",
        "day30_reduce": True,
        "require_up_close": True,
        "selection": CODE,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": "flag-rebound-close-v2+symbol_order+day_strict+day30_reduce+up_close",
    },
    {
        "name": "day_touch_reduce_up",
        "role": "touch_sensitivity",
        "target_matching": "day_touch",
        "day30_reduce": True,
        "require_up_close": True,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": 1.0,
        "strategy_version": (
            "flag-rebound-close-v2+flag_consolidation_10d_asc+"
            "day_touch+day30_reduce+up_close"
        ),
    },
    {
        "name": "day_strict_reduce_up_lower08",
        "role": "lower_target_sensitivity",
        "target_matching": "day_strict",
        "day30_reduce": True,
        "require_up_close": True,
        "selection": RANK,
        "lower_floor": 1.03,
        "lower_target_scale": float(LOWER_TARGET_SCALE),
        "strategy_version": (
            "flag-rebound-close-v2+flag_consolidation_10d_asc+"
            "day_strict+day30_reduce+up_close+lower08"
        ),
    },
)


def comparison_version_for(variant: dict) -> str:
    if variant["role"] == "fair_baseline":
        return FAIR_BASELINE_COMPARISON_VERSION
    return H2_COMPARISON_VERSION


def acceptance(baseline: dict, candidate: dict) -> dict:
    base = baseline["full_period"]
    cand = candidate["full_period"]
    annualized_ok = cand["annualized_net_return"] >= base["annualized_net_return"] - 0.02
    drawdown_ok = cand["max_drawdown"] < base["max_drawdown"]
    rolling_ok = candidate["rolling_12m_min"] > baseline["rolling_12m_min"]
    weak_ok = candidate["average_weak_capital_ratio"] < baseline["average_weak_capital_ratio"]
    return {
        "annualized_at_most_0_02_lower": annualized_ok,
        "drawdown_strictly_lower": drawdown_ok,
        "worst_rolling_12m_strictly_higher": rolling_ok,
        "average_weak_capital_strictly_lower": weak_ok,
        "all_pass": all((annualized_ok, drawdown_ok, rolling_ok, weak_ok)),
    }


def summary_row(variant: dict, summary: dict, base: dict | None) -> dict:
    full = summary["full_period"]
    row = {
        "name": variant["name"],
        "role": variant["role"],
        "target_matching": variant["target_matching"],
        "day30_reduce": variant["day30_reduce"],
        "require_up_close": variant["require_up_close"],
        "selection": variant["selection"],
        "lower_floor": variant["lower_floor"],
        "lower_target_scale": variant["lower_target_scale"],
        "ending_nav_cny": full["ending_nav_cny"],
        "annualized_net_return": full["annualized_net_return"],
        "max_drawdown": full["max_drawdown"],
        "rolling_12m_min": summary["rolling_12m_min"],
        "average_weak_capital_ratio": summary["average_weak_capital_ratio"],
        "net_win_rate": full["net_win_rate"],
        "mean_holding_sessions": full["mean_holding_sessions"],
        "closed_trades": full["closed_trades"],
        "filled_entries": summary["filled_entries"],
        "fills": summary["fills"],
        "total_costs_cny": summary["total_costs_cny"],
        "missed_big_winner_count": summary["missed_big_winner_count"],
        "source_commit": summary["source_commit"],
        "data_snapshot_id": summary["data_snapshot_id"],
    }
    if base is not None:
        row.update(acceptance(base, summary))
    return row


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _pct(value) -> str:
    return "-" if value is None else f"{float(value) * 100:.4f}%"


def _num(value) -> str:
    return "-" if value is None else f"{float(value):.4f}"


def write_report(
    path: Path,
    *,
    args,
    variants: list[dict],
    results: dict[str, dict],
    acceptances: dict[str, dict],
    baseline_name: str,
    ranking: dict | None,
) -> None:
    lines = [
        "# FLAG 2020-2026 对照报告",
        "",
        f"- 数据目录：`{args.data_dir}`",
        f"- 行情库：`{args.market_db}`",
        f"- 扫描模式：`{'rescan' if args.rescan else 'persisted scan'}`",
        (
            f"- 扫描起点：`{args.scan_start.isoformat()}`；"
            f"账户起点：`2020-01-02`；终点：`{args.end.isoformat()}`"
        ),
        (
            f"- 公平基准：`{baseline_name}`；验收门槛：年化最多低 0.02、"
            "回撤严格更小、最差滚动 12 个月严格更高、"
            "平均弱势资金占用严格更小。"
        ),
        "",
        "## 总表",
        "",
        (
            "| 变体 | 角色 | 目标撮合 | 日30减半 | 收涨确认 | 排序 | "
            "期末净值 | 年化 | 回撤 | 最差滚动12月 | 平均弱势资金 | "
            "胜率 | 平均持有 | 平仓 | 错过大赢家 | 四项 |"
        ),
        "|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for variant in variants:
        result = results[variant["name"]]
        full = result["full_period"]
        check = acceptances.get(variant["name"])
        lines.append(
            "| {name} | {role} | {target_matching} | {day30_reduce} | "
            "{require_up_close} | {selection} | "
            "{nav} | {annual} | {drawdown} | {rolling} | {weak} | "
            "{win} | {hold} | {closed} | {missed} | {passes} |".format(
                name=variant["name"],
                role=variant["role"],
                target_matching=variant["target_matching"],
                day30_reduce="是" if variant["day30_reduce"] else "否",
                require_up_close="是" if variant["require_up_close"] else "否",
                selection=variant["selection"],
                nav=f"{full['ending_nav_cny']:.2f}",
                annual=_pct(full["annualized_net_return"]),
                drawdown=_pct(full["max_drawdown"]),
                rolling=_pct(result["rolling_12m_min"]),
                weak=_pct(result["average_weak_capital_ratio"]),
                win=_pct(full["net_win_rate"]),
                hold=_num(full["mean_holding_sessions"]),
                closed=full["closed_trades"],
                missed=result["missed_big_winner_count"],
                passes="通过" if check and check["all_pass"] else "未通过" if check else "-",
            )
        )
    lines += ["", "## 逐年结果", ""]
    for variant in variants:
        result = results[variant["name"]]
        lines += [
            f"### {variant['name']}",
            "",
            "| 年 | 收益 | 回撤 | 平仓 | 胜率 | 平均持有 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for row in result["annual"]:
            lines.append(
                f"| {row['period']} | {_pct(row['net_return'])} | {_pct(row['max_drawdown'])} | "
                f"{row['closed_trades']} | {_pct(row['net_win_rate'])} | "
                f"{_num(row['mean_holding_sessions'])} |"
            )
        cash = result["cash_destinations"]
        lines += [
            "",
            "资金去向："
            f"初始 {cash['initial_capital_cny']:.2f} + 已实现 {cash['realized_net_pnl_cny']:.2f} "
            f"+ 未实现 {cash['open_unrealized_pnl_cny']:.2f} = 期末 {cash['ending_nav_cny']:.2f}；"
            f"期末现金 {cash['final_cash_cny']:.2f}、市值 {cash['final_market_value_cny']:.2f}、"
            f"应收 {cash['final_receivables_cny']:.2f}、"
            f"冻结 {cash['final_reserved_cash_cny']:.2f}。",
            "",
        ]
        diagnostics_path = path.parent / variant["name"] / "candidate_diagnostics.csv"
        if diagnostics_path.exists():
            with diagnostics_path.open(newline="") as stream:
                diagnostics = list(csv.DictReader(stream))
            missed = [item for item in diagnostics if item["missed"] == "True"]
            profitable = sum(
                item["forward_max_return_60d"] not in ("", "None")
                and float(item["forward_max_return_60d"]) > 0
                for item in missed
            )
            all_big = sorted(
                (
                    item
                    for item in missed
                    if item["missed_big_winner"] == "True"
                    and item["forward_max_return_60d"] not in ("", "None")
                ),
                key=lambda item: float(item["forward_max_return_60d"]),
                reverse=True,
            )
            unique_big = {}
            for item in all_big:
                unique_big.setdefault((item["symbol"], item["confirmation_date"]), item)
            big = list(unique_big.values())[:5]
            lines.append(
                f"被筛掉候选 {len(missed)} 个，其中未来 60 日最高价高于策略限价 {profitable} 个；"
                f"错过大赢家 {len(all_big)} 个（按信号计，按股票+确认日去重后 "
                f"{len(unique_big)} 个；仅列前 5 个）。"
            )
            if big:
                lines += [
                    "",
                    "| 错过大赢家 | 确认日 | 未来60日最高涨幅 | 原因 |",
                    "|---|---|---:|---|",
                ]
                for item in big:
                    lines.append(
                        f"| {item['symbol']} | {item['confirmation_date']} | "
                        f"{_pct(item['forward_max_return_60d'])} | {item['reason']} |"
                    )
            lines.append("")
    if ranking is not None:
        lines += [
            "## 真实排序竞争与成交差异",
            "",
            f"- 有候选的确认日：{ranking['days']}",
            f"- 多候选日：{ranking['multi_candidate_days']}",
            f"- 真正受五仓约束日：{ranking['five_position_constraint_days']}",
            f"- 真正受资金约束日：{ranking['budget_constraint_days']}",
            f"- 任一五仓或资金约束日：{ranking['binding_constraint_days']}",
            f"- 账户路径相同日：{ranking['same_account_state_days']}",
            f"- 账户路径分叉日：{ranking['path_diverged_days']}",
            f"- 首次路径分叉：`{ranking['first_path_divergence_date'] or '无'}`",
            f"- 排序变化日：{ranking['rank_changed_days']}",
            f"- 入选集合变化日：{ranking['selected_set_changed_days']}",
            f"- 申报集合变化日：{ranking['submitted_set_changed_days']}",
            f"- 成交集合变化日：{ranking['filled_set_changed_days']}",
            f"- 成交股数变化日：{ranking['filled_shares_changed_days']}",
            f"- 任一成交差异日：{ranking['days_with_any_fill_difference']}",
            "",
            "逐日候选与成交差异见 `ranking_diagnostics.json`。",
            "",
        ]
    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--market-db", type=Path, default=None)
    parser.add_argument("--out-root", type=Path, required=True)
    parser.add_argument("--scan-start", type=date.fromisoformat, default=date(2020, 1, 2))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 10))
    parser.add_argument("--rescan", action="store_true")
    parser.add_argument("--only", default=None)
    args = parser.parse_args()

    if args.data_dir is None and args.market_db is None:
        raise SystemExit("须提供 --market-db 或兼容的 --data-dir")
    args.market_db = (
        (args.market_db if args.market_db is not None else args.data_dir / "market.sqlite")
        .expanduser()
        .resolve()
    )
    args.data_dir = (
        args.data_dir.expanduser().resolve() if args.data_dir is not None else args.market_db.parent
    )
    if not args.market_db.is_file():
        raise SystemExit(f"找不到行情数据库：{args.market_db}")

    out_root = args.out_root.resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    selected = set(args.only.split(",")) if args.only else None
    variants = [item for item in VARIANTS if selected is None or item["name"] in selected]
    if not variants:
        raise SystemExit("没有匹配的变体")
    if args.scan_start < date(2020, 1, 2) and not args.rescan:
        raise SystemExit("使用 2019 预热行情时必须 --rescan，不能沿用旧 scan.json")

    if args.rescan:
        market = replay.MarketInput(
            data_dir=args.data_dir,
            market_db=args.market_db,
            out_dir=out_root,
            start=args.scan_start,
            end=args.end,
        )
        market.scan()
    shared_scan = out_root / "scan.json"

    results: dict[str, dict] = {}
    contexts: dict[str, tuple] = {}
    for variant in variants:
        variant_out = out_root / variant["name"]
        variant_out.mkdir(parents=True, exist_ok=True)
        if shared_scan.exists():
            shutil.copy2(shared_scan, variant_out / "scan.json")
        needs_context = variant["name"] in {
            "day_strict_reduce_up",
            "day_strict_reduce_up_code",
        }
        opening_fill_basis = variant.get("opening_fill_basis", H2_OPENING_FILL_BASIS)
        result = replay.run_variant(
            args.data_dir,
            variant_out,
            market_db=args.market_db,
            selection=variant["selection"],
            target_matching=variant["target_matching"],
            day30_reduce=variant["day30_reduce"],
            require_up_close=variant["require_up_close"],
            lower_floor=variant["lower_floor"],
            lower_target_scale=variant["lower_target_scale"],
            opening_fill_basis=opening_fill_basis,
            strategy_version=variant["strategy_version"],
            comparison_version=comparison_version_for(variant),
            study_id="flag-2020-2026-r1-r4-comparison",
            rescan=False,
            scan_start=args.scan_start,
            end=args.end,
            return_context=needs_context,
        )
        if needs_context:
            summary, account, runner, snapshot = result
            results[variant["name"]] = summary
            contexts[variant["name"]] = (account, runner, snapshot)
        else:
            results[variant["name"]] = result

    weak_precision_rows = []
    for variant in variants:
        path = out_root / variant["name"] / "weak_precision_reconciliation.csv"
        if not path.exists():
            continue
        with path.open(newline="") as stream:
            weak_precision_rows.extend(
                {"variant": variant["name"], **row}
                for row in csv.DictReader(stream)
            )
    if weak_precision_rows:
        write_csv(out_root / "weak_precision_reconciliation.csv", weak_precision_rows)

    baseline_name = "day_strict"
    baseline = results.get(baseline_name)
    rows = [summary_row(variant, results[variant["name"]], baseline) for variant in variants]
    acceptances = {row["name"]: row for row in rows} if baseline is not None else {}
    write_csv(out_root / "comparison_summary.csv", rows)

    ranking = None
    if "day_strict_reduce_up" in contexts and "day_strict_reduce_up_code" in contexts:
        width_account = contexts["day_strict_reduce_up"][0]
        code_account = contexts["day_strict_reduce_up_code"][0]
        diagnostics = compare_flag_rankings(width_account, code_account)
        multi_candidate_days = sum(item["multi_candidate"] for item in diagnostics)
        ranking = {
            "days": len(diagnostics),
            "competition_days": multi_candidate_days,
            "multi_candidate_days": multi_candidate_days,
            "five_position_constraint_days": sum(
                item["position_slot_constrained"] for item in diagnostics
            ),
            "budget_constraint_days": sum(item["budget_constrained"] for item in diagnostics),
            "binding_constraint_days": sum(
                item["five_position_or_budget_constrained"] for item in diagnostics
            ),
            "same_account_state_days": sum(
                item["same_account_state"] is True for item in diagnostics
            ),
            "path_diverged_days": sum(item["same_account_state"] is False for item in diagnostics),
            "first_path_divergence_date": next(
                (
                    item["confirmation_date"]
                    for item in diagnostics
                    if item["same_account_state"] is False
                ),
                None,
            ),
            "rank_changed_days": sum(item["rank_changed"] for item in diagnostics),
            "selected_set_changed_days": sum(item["selected_set_changed"] for item in diagnostics),
            "submitted_set_changed_days": sum(
                item["submitted_set_changed"] for item in diagnostics
            ),
            "filled_set_changed_days": sum(item["filled_set_changed"] for item in diagnostics),
            "filled_shares_changed_days": sum(
                item["filled_shares_changed"] for item in diagnostics
            ),
            "days_with_any_fill_difference": sum(
                item["filled_set_changed"] or item["filled_shares_changed"] for item in diagnostics
            ),
        }
        (out_root / "ranking_diagnostics.json").write_text(
            json.dumps(diagnostics, ensure_ascii=False, indent=2, default=str) + "\n"
        )

    comparison_scan = out_root / "scan.json"
    if not comparison_scan.exists():
        comparison_scan = args.data_dir / "scan.json"
    if not comparison_scan.exists():
        raise SystemExit("找不到本次比较使用的 scan.json")

    opening_bases = {summary["opening_fill_basis"] for summary in results.values()}
    payload = {
        "window": {"start": "2020-01-02", "end": args.end.isoformat()},
        "scan_start": args.scan_start.isoformat(),
        "rescan": args.rescan,
        "input_mode": "preheated_rescan" if args.rescan else "persisted_scan",
        "baseline": baseline_name,
        "opening_fill_basis": opening_bases.pop() if len(opening_bases) == 1 else "mixed",
        "weak_precision_reconciliation_rows": len(weak_precision_rows),
        "ranking": ranking,
        "variants": {name: results[name] for name in results},
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "input_files": {
            args.market_db.name: {
                "path": str(args.market_db),
                "bytes": args.market_db.stat().st_size,
                "sha256": sha256_file(args.market_db),
            },
            "comparison_scan.json": {
                "path": str(comparison_scan.resolve()),
                "bytes": comparison_scan.stat().st_size,
                "sha256": sha256_file(comparison_scan),
            },
        },
        "acceptance": {
            name: acceptance(baseline, results[name]) for name in results if baseline is not None
        },
    }
    (out_root / "comparison_summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    )
    write_report(
        out_root / "report.md",
        args=args,
        variants=variants,
        results=results,
        acceptances=acceptances,
        baseline_name=baseline_name,
        ranking=ranking,
    )
    print(json.dumps({"rows": rows, "ranking": ranking}, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
