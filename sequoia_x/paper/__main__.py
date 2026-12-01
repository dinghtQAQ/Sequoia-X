"""在本地登记独立纸面账户、收盘行情、申报与复核。"""

import argparse
import sqlite3
from datetime import date
from pathlib import Path

from sequoia_x.planning.models import MarketSnapshot
from sequoia_x.planning.store import PlanStore
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.statistics import BaselineReport, load_report

from .account import PaperAccount
from .models import PaperAlert, PaperConfig, PaperDay, PaperSubmission


def _inputs(
    market_path: Path | None,
    report_path: Path | None,
    report_sha256: str | None,
) -> tuple[MarketSnapshot | None, BaselineReport | None, tuple[str, ...]]:
    market = report = None
    errors = []
    if market_path is not None:
        try:
            market = MarketSnapshot.model_validate_json(market_path.read_text(encoding="utf8"))
        except (ValueError, OSError) as error:
            errors.append(f"行情输入不可用：{error}")
    if report_path is not None or report_sha256:
        try:
            if report_path is None or not report_sha256:
                raise ValueError("研究报告须同时提供文件和原始 sha256")
            report = load_report(report_path, report_sha256)
        except (ValueError, OSError) as error:
            errors.append(f"研究报告不可用：{error}")
    return market, report, tuple(errors)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Sequoia-X 独立纸面账户与开盘限价模拟")
    parser.add_argument("--paper-store", type=Path, default=Path("data/paper-trading.sqlite"))
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("init", help="冻结账户、收集条件和复核日期")
    start.add_argument("config", type=Path)
    close = commands.add_parser("close", help="接收收盘观察、对账并冻结条件计划")
    close.add_argument("--session", type=date.fromisoformat, help="待核对的会话，默认上海当日")
    submit = commands.add_parser("submit", help="开盘集合竞价前持久登记申报")
    for command in (close, submit):
        command.add_argument("--plan-store", type=Path, default=Path("data/paper-plans.sqlite"))
        command.add_argument("--registry", type=Path, default=Path("data/research.sqlite"))
        command.add_argument("--market", type=Path)
        command.add_argument("--report", type=Path)
        command.add_argument("--report-sha256")
    cancel = commands.add_parser("cancel", help="集合竞价前登记人工撤单")
    cancel.add_argument("order_id")
    exclude = commands.add_parser("exclude", help="核实差异后登记整批执行缺口")
    exclude.add_argument("session", type=date.fromisoformat)
    exclude.add_argument("--input-id", required=True)
    for command in (cancel, exclude):
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
    commands.add_parser("history", help="读取追加账本")
    commands.add_parser("report", help="报告纸面日常指标和运行缺口")
    commands.add_parser("review", help="在预定日期冻结当时可知的诊断报告")
    args = parser.parse_args(argv)
    try:
        if args.command in ("close", "submit"):
            paper_path = args.paper_store.resolve()
            for store_path in (args.plan_store, args.registry):
                other_path = store_path.resolve()
                if paper_path == other_path or (
                    paper_path.exists()
                    and other_path.exists()
                    and paper_path.samefile(other_path)
                ):
                    raise ValueError("纸面账本必须与计划存档和研究登记簿分开")
        account = PaperAccount(args.paper_store)
        if args.command == "history":
            for event in account.history():
                print(event.model_dump_json())
            return
        if args.command == "init":
            result = account.start(
                PaperConfig.model_validate_json(args.config.read_text(encoding="utf8"))
            )
        elif args.command == "report":
            result = account.report()
        elif args.command == "review":
            result = account.review()
        elif args.command == "cancel":
            result = account.cancel(args.order_id, actor=args.actor, reason=args.reason)
        elif args.command == "exclude":
            result = account.exclude_batch(
                args.session,
                input_id=args.input_id,
                actor=args.actor,
                reason=args.reason,
            )
        else:
            plans = PlanStore(args.plan_store)
            registry = ResearchRegistry(args.registry) if args.registry.exists() else None
            market, report, errors = _inputs(args.market, args.report, args.report_sha256)
            if args.command == "close":
                result = account.close(
                    plans,
                    registry,
                    market,
                    report=report,
                    report_file_sha256=args.report_sha256,
                    session=args.session,
                    input_errors=errors,
                )
            else:
                result = account.submit(
                    plans,
                    registry,
                    market,
                    report=report,
                    report_file_sha256=args.report_sha256,
                    input_errors=errors,
                )
        print(result.model_dump_json())
        if isinstance(result, PaperAlert) or (
            isinstance(result, PaperDay | PaperSubmission) and result.status == "paused"
        ):
            parser.exit(2)
    except (ValueError, KeyError, OSError, sqlite3.DatabaseError) as error:
        parser.exit(1, f"纸面账户操作失败：{error}\n")


if __name__ == "__main__":
    main()
