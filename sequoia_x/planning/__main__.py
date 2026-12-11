"""显式导入行情/账户，冻结计划；通知必须显式选择。"""

import argparse
import sqlite3
from datetime import date, datetime
from pathlib import Path

from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.statistics import load_report

from .daily import MARKET_ZONE, generate_plan
from .models import AccountSnapshot, DailyPlan, MarketSnapshot, PlanRequest
from .operator_selection import FLAG_REBOUND_STUDY
from .reporting import render_plan
from .store import PlanStore


def _archived_close(
    store: PlanStore, study_id: str, on: date, account_id: str
) -> DailyPlan | None:
    return next(
        (
            frozen.plan
            for frozen in reversed(store.history(study_id, on))
            if frozen.plan.request.data_cutoff.astimezone(MARKET_ZONE).date() == on
            and frozen.plan.account
            and frozen.plan.account.account_id == account_id
        ),
        None,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Sequoia-X 单策略每日条件计划；历史回填使用 python main.py --backfill",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="导入明确快照并追加冻结计划")
    generate.add_argument("--study-id", default="ma-baseline")
    generate.add_argument(
        "--date",
        dest="signal_date",
        type=date.fromisoformat,
        default=datetime.now(MARKET_ZONE).date(),
    )
    generate.add_argument("--cutoff", type=datetime.fromisoformat)
    generate.add_argument(
        "--observation-start", type=date.fromisoformat, help="FLAG 反弹的手工账户启用日"
    )
    generate.add_argument(
        "--operator-version",
        help="明确选择 FLAG 用户选用版本；省略时按原启用日期选择",
    )
    generate.add_argument("--market", type=Path)
    generate.add_argument("--account", type=Path)
    generate.add_argument("--submission-account", type=Path, help="开盘集合竞价前的最新账户快照")
    generate.add_argument("--report", type=Path)
    generate.add_argument("--report-sha256")
    generate.add_argument("--registry", type=Path, default=Path("data/research.sqlite"))
    generate.add_argument("--revision-reason", default="日常计算")
    generate.add_argument("--notify", action="store_true", help="显式发送同一份冻结报告到 Bark")
    show = commands.add_parser("show", help="读取一个不可覆盖的历史计划")
    show.add_argument("plan_id")
    history = commands.add_parser("history", help="列出指定研究和交易日的全部修订")
    history.add_argument("--study-id", required=True)
    history.add_argument("--date", dest="signal_date", type=date.fromisoformat, required=True)
    for command in (generate, show, history):
        command.add_argument("--store", type=Path, default=Path("data/daily-plans.sqlite"))
        command.add_argument("--json", action="store_true", help="输出完整冻结 JSON")
    args = parser.parse_args(argv)
    try:
        store = PlanStore(args.store)
        if args.command == "history":
            for frozen in store.history(args.study_id, args.signal_date):
                print(frozen.model_dump_json() if args.json else render_plan(frozen))
            return
        if args.command == "show":
            frozen = store.get(args.plan_id)
        else:
            errors = []
            market = report = None
            if args.market:
                try:
                    market = MarketSnapshot.model_validate_json(
                        args.market.read_text(encoding="utf8")
                    )
                except (ValueError, OSError) as error:
                    errors.append(f"行情输入不可用：{error}")

            def read_account(path: Path | None, label: str) -> AccountSnapshot | None:
                if path is None:
                    return None
                try:
                    return AccountSnapshot.model_validate_json(path.read_text(encoding="utf8"))
                except (ValueError, OSError) as error:
                    errors.append(f"{label}输入不可用：{error}")
                    return None

            account = read_account(args.account, "收盘账户")
            submission_account = read_account(args.submission_account, "申报前账户")
            if args.report or args.report_sha256:
                try:
                    if not args.report or not args.report_sha256:
                        raise ValueError("研究报告须同时提供文件和原始 sha256")
                    report = load_report(args.report, args.report_sha256)
                except (ValueError, OSError) as error:
                    errors.append(f"研究报告不可用：{error}")
            request = PlanRequest(
                study_id=args.study_id,
                signal_date=args.signal_date,
                data_cutoff=args.cutoff or (market.as_of if market else datetime.now(MARKET_ZONE)),
                revision_reason=args.revision_reason,
                observation_start=args.observation_start,
                operator_version=args.operator_version,
            )
            operator = args.study_id == FLAG_REBOUND_STUDY
            if request.observation_start and not operator:
                raise ValueError("--observation-start 只用于 flag-rebound")
            if request.operator_version and not operator:
                raise ValueError("--operator-version 只用于 flag-rebound")
            closing_plan = previous_signal_plan = None
            if operator and account and market:
                on = request.signal_date
                if request.data_cutoff.astimezone(MARKET_ZONE).date() > on:
                    closing_plan = _archived_close(store, args.study_id, on, account.account_id)
                else:
                    previous = next(
                        (day for day in reversed(market.snapshot.calendar) if day < on), None
                    )
                    if previous:
                        previous_signal_plan = _archived_close(
                            store, args.study_id, previous, account.account_id
                        )
            frozen = store.freeze(
                generate_plan(
                    None if operator else ResearchRegistry(args.registry),
                    request,
                    market=market,
                    account=account,
                    submission_account=submission_account,
                    report=report,
                    input_errors=tuple(errors),
                    report_file_sha256=args.report_sha256 if report else None,
                    closing_plan=closing_plan,
                    previous_signal_plan=previous_signal_plan,
                )
            )
        print(frozen.model_dump_json() if args.json else render_plan(frozen))
        if args.command == "generate" and args.notify:
            from sequoia_x.core.config import get_settings
            from sequoia_x.notify.bark import BarkNotifier

            if not BarkNotifier(get_settings()).send_plan(frozen):
                parser.exit(1, "计划已冻结，Bark 通知失败；可按 plan_id 重读报告\n")
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as error:
        parser.exit(1, f"计划操作失败：{error}\n")


if __name__ == "__main__":
    main()
