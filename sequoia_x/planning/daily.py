"""生成可复算的收盘后单策略计划，不读取实时行情或发出交易。"""

import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import ROUND_DOWN, Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from sequoia_x.research.dataset import DailyBar, DatasetSnapshot, audit_dataset
from sequoia_x.research.flag import replay_flag_signals
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.replay import (
    ExecutionPolicy,
    Signal,
    quote_open_fill,
    replay_ma_signals,
    signal_frame,
)
from sequoia_x.research.statistics import BaselineReport

from .approval import ApprovedExit, ApprovedStrategy, resolve_exit, resolve_strategy
from .models import (
    AccountSnapshot,
    ConditionalOrder,
    DailyPlan,
    MarketSnapshot,
    PlanItem,
    PlanRequest,
)

MARKET_ZONE = ZoneInfo("Asia/Shanghai")
EXIT_RULE = "实际入场为第1个市场交易日；第60日收盘后，下一交易日开盘限价退出；受阻逐日重试，遵守T+1"
INVALIDATION = (
    "核实申报日证券状态、原始涨跌停价格、数量单位及费用，否则不申报",
    "只在指定交易日开盘申报；买单未成交或部分成交余量当日失效，不自动延期",
    "开盘涨停不假设买入，开盘跌停不假设卖出；停牌、资金或容量不足不虚构成交",
    "持仓或订单快照变化、信号撤销或数据修订时重新冻结计划，不能覆盖历史",
)


@dataclass(frozen=True)
class Observation:
    signal: Signal | None
    reasons: tuple[str, ...]
    data_ready: bool


def planner_fingerprint() -> str:
    root = Path(__file__).parent
    return sha256(
        b"".join(
            (root / name).read_bytes()
            for name in (
                "models.py",
                "approval.py",
                "daily.py",
                "reporting.py",
                "store.py",
                "__main__.py",
            )
        )
    ).hexdigest()


def _split_snapshot(snapshot: DatasetSnapshot) -> dict[str, DatasetSnapshot]:
    """按证券索引一次，避免逐股审计反复扫描全市场记录。"""
    bars, states, actions = defaultdict(list), defaultdict(list), defaultdict(list)
    for bar in snapshot.bars:
        bars[bar.symbol].append(bar)
    for state in snapshot.states:
        states[state.symbol].append(state)
    for action in snapshot.actions:
        actions[action.symbol].append(action)
    return {
        symbol: snapshot.model_copy(
            update={
                "manifest": snapshot.manifest.model_copy(update={"symbols": (symbol,)}),
                "bars": tuple(bars[symbol]),
                "states": tuple(states[symbol]),
                "actions": tuple(actions[symbol]),
            }
        )
        for symbol in snapshot.manifest.symbols
    }


def _market_time_reasons(request: PlanRequest, market: MarketSnapshot | None) -> list[str]:
    on = request.signal_date
    close = datetime.combine(on, time(15), MARKET_ZONE)
    reasons = []
    if request.data_cutoff.astimezone(MARKET_ZONE).date() != on or request.data_cutoff < close:
        reasons.append("截止时间必须为信号日收盘后（Asia/Shanghai）")
    if market is None:
        reasons.append("缺少明确的行情快照")
    else:
        snapshot = market.snapshot
        if on not in snapshot.calendar:
            reasons.append("信号日不是已核实日历中的交易日（休市或日历缺失）")
        if (
            snapshot.manifest.end != on
            or snapshot.manifest.as_of != on
            or not snapshot.manifest.start <= on
            or market.as_of.astimezone(MARKET_ZONE).date() != on
            or not close <= market.as_of <= request.data_cutoff
        ):
            reasons.append("行情过期、越过截止时间或尚未收盘")
    return reasons


def _input_reasons(
    request: PlanRequest,
    market: MarketSnapshot | None,
    account: AccountSnapshot | None,
    approved: ApprovedStrategy | None,
) -> list[str]:
    on = request.signal_date
    close = datetime.combine(on, time(15), MARKET_ZONE)
    reasons = _market_time_reasons(request, market)
    if market:
        snapshot = market.snapshot
        if market.sync_failures:
            reasons.append("单股同步失败：" + ",".join(sorted(set(market.sync_failures))))
        if approved and snapshot.manifest.universe_id != approved.frozen.protocol.universe:
            reasons.append("行情股票池不是通过版本声明的股票池")
        if not any(day > on for day in snapshot.calendar):
            reasons.append("缺少下一市场交易日；不按自然日推算有效期")
        known = set(snapshot.manifest.symbols)
        supplied_symbols = (
            [bar.symbol for bar in snapshot.bars]
            + [state.symbol for state in snapshot.states]
            + [action.symbol for action in snapshot.actions]
        )
        if any(symbol not in known for symbol in supplied_symbols):
            reasons.append("行情、状态或公司行动包含声明股票池外的证券")
    if account is None:
        reasons.append("缺少明确的当前持仓/订单快照，不能假定空仓")
    else:
        if not account.complete or not close <= account.as_of <= request.data_cutoff:
            reasons.append("账户快照未声明完整、已过期或越过截止时间")
        if account.as_of.astimezone(MARKET_ZONE).date() != on:
            reasons.append("账户快照与信号交易日不一致")
        if any(position.acquired_on > on for position in account.positions):
            reasons.append("持仓包含尚未发生的入场")
        if any(order.signal_date > on for order in account.orders):
            reasons.append("订单包含未来信号")
        if any(
            order.side == "buy"
            and order.status == "pending"
            and order.valid_on > on
            and order.cash_budget is None
            for order in account.orders
        ):
            reasons.append("有效买单缺少明确资金预算，无法核对同证券资金上限")
        if market:
            if any(
                position.acquired_on not in market.snapshot.calendar
                for position in account.positions
            ):
                reasons.append("交易日历未覆盖持仓实际入场日，无法计算持有期")
            if any(
                position.symbol not in market.snapshot.manifest.symbols
                for position in account.positions
            ):
                reasons.append("行情未覆盖现有持仓")
            closes = {
                bar.symbol: bar.close
                for bar in market.snapshot.bars_as_of(on)
                if bar.date == on
                and bar.price_basis == "raw"
                and bar.status == "trading"
                and bar.close is not None
            }
            marked = sum(
                position.quantity * closes[position.symbol]
                for position in account.positions
                if position.symbol in closes
            )
            if account.available_cash + marked > account.nav + 0.01:
                reasons.append("账户可用现金与当日持仓市值超过声明净值，须核对快照")
    return reasons


def _capital_reasons(
    account: AccountSnapshot | None,
    approved: ApprovedStrategy | None,
    on: date,
) -> tuple[str, ...]:
    if account is None or approved is None:
        return ()
    version = approved.frozen.protocol.strategy_version
    if any(position.strategy_version != version for position in account.positions) or any(
        order.strategy_version != version and order.status == "pending" and order.valid_on > on
        for order in account.orders
    ):
        return ("账户含其他策略版本的持仓/挂单，未独立验证共享资金联合策略",)
    return ()


def _observe(
    snapshot: DatasetSnapshot,
    on: date,
    approved: ApprovedStrategy,
) -> Observation:
    symbol = snapshot.manifest.symbols[0]
    state = snapshot.state_at(symbol, on)
    bar = next((bar for bar in snapshot.bars_as_of(on) if bar.date == on), None)
    if state is None or bar is None:
        return Observation(None, ("缺少当日行情或证券状态",), False)
    if not state.listed or state.suspended or bar.status == "suspended":
        return Observation(None, ("当日未上市或停牌，不产生当日信号",), True)
    frame = signal_frame(snapshot, symbol, on)
    needed = 21 if approved.family == "ma" else 40
    if len(frame) < needed:
        return Observation(None, (f"预热不足：需要{needed}根当时可知的有效行情",), False)
    # 将研究区间限制在当日，保留全部预热，复用已检验的信号实现。
    today = snapshot.model_copy(
        update={
            "manifest": snapshot.manifest.model_copy(update={"start": on, "end": on}),
        }
    )
    signals = (
        replay_ma_signals(today, through=on)
        if approved.family == "ma"
        else replay_flag_signals(snapshot, through=on).signals
    )
    signal = next((item for item in signals if item.signal_date == on), None)
    return Observation(signal, () if signal else ("当日未形成已验证策略的信号",), True)


def _condition(
    market: MarketSnapshot,
    execution: ExecutionPolicy,
    *,
    symbol: str,
    side: Literal["buy", "sell"],
    session: date | None,
    quantity: int,
    budget: float = 0,
    acquired_on: date | None = None,
) -> tuple[ConditionalOrder, tuple[str, ...]]:
    state = next(
        (
            rule
            for rule in market.next_session_rules
            if rule.symbol == symbol
            and rule.effective_date == session
            and rule.available_on <= market.snapshot.manifest.end
        ),
        None,
    )
    reasons = []
    price_low = price_high = limit = None
    planned = 0
    if state is None:
        reasons.append("待核实申报日原始价格边界与申报规则；未就绪前不申报")
    elif quantity > 0:
        preview = quote_open_fill(
            None,
            state,
            side,
            quantity,
            budget,
            execution,
            acquired_on=acquired_on,
        )
        if preview.submitted_quantity:
            price_low, price_high = state.limit_down, state.limit_up
            limit, planned = preview.limit_price, preview.submitted_quantity
        else:
            reasons.append("申报条件未通过：" + preview.reason)
    else:
        reasons.append("数量或可用资金不足，不申报")
    return ConditionalOrder(
        side=side,
        session=session,
        trigger="信号后下一市场交易日开盘限价入场" if side == "buy" else EXIT_RULE,
        valid_until=session,
        minimum_price=price_low,
        maximum_price=price_high,
        limit_price=limit,
        rules_source=market.rules_source if state else None,
        rules=state,
        requested_quantity=quantity,
        planned_quantity=planned,
        cash_budget=budget,
        invalidation=INVALIDATION,
    ), tuple(reasons)


def generate_plan(
    registry: ResearchRegistry,
    request: PlanRequest,
    *,
    market: MarketSnapshot | None,
    account: AccountSnapshot | None,
    report: BaselineReport | None = None,
    input_errors: tuple[str, ...] = (),
    report_file_sha256: str | None = None,
) -> DailyPlan:
    """一次计算只使用显式输入；同样的输入产生相同内容和 plan_id。"""
    request = PlanRequest.model_validate_json(request.model_dump_json())
    if market:
        market = MarketSnapshot.model_validate_json(market.model_dump_json())
    if account:
        account = AccountSnapshot.model_validate_json(account.model_dump_json())
    approved, approval_reasons = resolve_strategy(registry, request, report)
    data_reasons = [*input_errors, *_input_reasons(request, market, account, approved)]
    capital_reasons = _capital_reasons(account, approved, request.signal_date)
    on = request.signal_date
    next_session = (
        next((day for day in market.snapshot.calendar if day > on), None) if market else None
    )
    version = approved.frozen.protocol.strategy_version if approved else None
    trading = approved.frozen.protocol.trading if approved else None
    selection = approved.selection if approved else None
    ordering = (
        f"已冻结中性顺序：{selection.selection}（seed={selection.seed}），未验证收益排序"
        if selection
        else "无通过策略，不提供收益排序"
    )
    parts = _split_snapshot(market.snapshot) if market else {}
    bars: dict[str, DailyBar] = {}
    observations: dict[str, Observation] = {}
    clock_reasons = _market_time_reasons(request, market)
    for symbol, part in parts.items():
        audit = audit_dataset(part)
        data_reasons.extend(f"{symbol}：{reason}" for reason in audit.reasons)
        bar = next(
            (bar for bar in part.bars_as_of(on) if bar.date == on and bar.price_basis == "raw"),
            None,
        )
        if bar and bar.status == "trading":
            bars[symbol] = bar
        if not approved:
            observations[symbol] = Observation(None, approval_reasons, False)
        elif clock_reasons or not audit.replay_eligible:
            observations[symbol] = Observation(None, tuple(clock_reasons) + audit.reasons, False)
        elif market and symbol in market.sync_failures:
            observations[symbol] = Observation(None, ("当日同步失败，不生成信号",), False)
        else:
            observations[symbol] = _observe(part, on, approved)
            if not observations[symbol].data_ready:
                data_reasons.extend(
                    f"{symbol}：{reason}" for reason in observations[symbol].reasons
                )
    data_reasons = list(dict.fromkeys(data_reasons))
    blocked = bool(data_reasons or capital_reasons) or approved is None
    items: list[PlanItem] = []

    def item(*, symbol: str, signal_date: date = on, **values) -> PlanItem:
        bar = bars.get(symbol)
        values.setdefault(
            "max_position_fraction", trading.max_position_fraction if trading else None
        )
        if approved and values.get("strategy_version") == version:
            values.setdefault("protocol_id", approved.frozen.protocol_id)
            values.setdefault("experiment_id", approved.report.experiment_id)
            values.setdefault("report_id", approved.report.report_id)
            values.setdefault("execution_policy_id", approved.execution.policy_id)
        return PlanItem(
            symbol=symbol,
            signal_date=signal_date,
            data_cutoff=request.data_cutoff,
            display_order=len(items) + 1,
            ordering_basis=ordering,
            raw_close=bar.close if bar else None,
            raw_close_date=bar.date if bar else None,
            market_state=parts[symbol].state_at(symbol, on) if symbol in parts else None,
            exit_rule=EXIT_RULE if approved else None,
            **values,
        )

    positions = account.positions if account else ()
    orders = account.orders if account else ()
    pending = [order for order in orders if order.status == "pending" and order.valid_on > on]
    for order in sorted(orders, key=lambda order: order.order_id):
        active = order in pending
        items.append(
            item(
                item_id="order:" + order.order_id,
                kind="order",
                symbol=order.symbol,
                signal_date=order.signal_date,
                signal_id=order.signal_id,
                strategy_version=order.strategy_version,
                state=("pending_entry" if order.side == "buy" else "pending_exit")
                if active
                else "invalidated",
                reasons=("已有账户订单，仅跟踪，不重复提交",)
                if active
                else (f"账户订单已{order.status}或DAY有效期已过",),
            )
        )
    for position in sorted(positions, key=lambda position: position.position_id):
        sessions = market.snapshot.calendar if market else ()
        held = sum(position.acquired_on <= day <= on for day in sessions)
        future = tuple(day for day in sessions if day >= position.acquired_on)
        exit_on = future[60] if len(future) > 60 else None
        due = held >= 60
        pending_exit_quantity = sum(
            order.quantity
            for order in pending
            if order.side == "sell"
            and order.symbol == position.symbol
            and order.signal_id == position.signal_id
        )
        existing_exit = pending_exit_quantity > 0
        remaining = max(
            0, min(position.available_quantity, position.quantity - pending_exit_quantity)
        )
        condition = None
        exit_contract = None
        contract_reasons: tuple[str, ...] = ()
        if approved and position.strategy_version == version:
            exit_contract = ApprovedExit(
                approved.frozen,
                approved.execution,
                approved.report.experiment_id,
                approved.report.report_id,
            )
        elif approved:
            exit_contract, contract_reasons = resolve_exit(
                registry, request, position.strategy_version
            )
        # 混合版本禁止新入场，但有原通过契约的存量持仓仍按原规则退出。
        reasons = (*data_reasons, *approval_reasons, *contract_reasons)
        if not reasons and exit_contract and market and due and remaining > 0:
            condition, reasons = _condition(
                market,
                exit_contract.execution,
                symbol=position.symbol,
                side="sell",
                session=next_session,
                quantity=remaining,
                budget=account.available_cash if account else 0,
                acquired_on=position.acquired_on,
            )
        if existing_exit:
            reasons = (*reasons, "已有该信号的退出挂单，只计划未覆盖的可卖余量")
        items.append(
            item(
                item_id="position:" + position.position_id,
                kind="position",
                symbol=position.symbol,
                signal_date=position.signal_date,
                signal_id=position.signal_id,
                strategy_version=position.strategy_version,
                state="pending_exit" if due or existing_exit else "holding",
                reasons=reasons,
                holding_sessions=held,
                exit_not_before=exit_on,
                order=condition,
                protocol_id=exit_contract.frozen.protocol_id if exit_contract else None,
                experiment_id=exit_contract.experiment_id if exit_contract else None,
                report_id=exit_contract.report_id if exit_contract else None,
                execution_policy_id=exit_contract.execution.policy_id if exit_contract else None,
                max_position_fraction=(
                    exit_contract.frozen.protocol.trading.max_position_fraction
                    if exit_contract
                    else None
                ),
            )
        )
    candidates = sorted(
        symbol for symbol, observation in observations.items() if observation.signal
    )
    if selection and selection.selection == "seeded_shuffle":
        random.Random(f"{selection.seed}:{on.isoformat()}").shuffle(candidates)
    candidates.extend(
        sorted(symbol for symbol, observation in observations.items() if not observation.signal)
    )
    selected = 0
    available_cash = Decimal(str(account.available_cash if account else 0))
    occupied = {position.symbol for position in positions}
    occupied.update(order.symbol for order in pending if order.side == "buy")
    symbol_budgets: dict[str, Decimal] = defaultdict(Decimal)
    for position in positions:
        bar = bars.get(position.symbol)
        if bar and bar.close is not None:
            symbol_budgets[position.symbol] += Decimal(str(bar.close)) * position.quantity
    for order in pending:
        if order.side == "buy" and order.cash_budget is not None:
            symbol_budgets[order.symbol] += Decimal(str(order.cash_budget))
    signals_found = 0
    for symbol in candidates:
        signal = observations[symbol].signal
        rejected = observations[symbol].reasons
        state: Literal["candidate", "pending_entry", "invalidated"] = "invalidated"
        condition = None
        if signal:
            signals_found += 1
            rejected = (*data_reasons, *capital_reasons, *approval_reasons) if blocked else ()
            if not rejected and approved and trading and selection and market and account:
                if symbol in occupied and trading.repeat_signal_policy == "ignore_while_open":
                    rejected = ("已有持仓或待触发订单，忽略重复信号",)
                elif any(position.signal_id == signal.signal_id for position in positions) or any(
                    order.signal_id == signal.signal_id for order in orders
                ):
                    rejected = ("账户已记录该信号，不重复生成计划",)
                elif selected >= selection.daily_entry_slots:
                    rejected = ("达到冻结的每日入场名额上限",)
                elif symbol not in occupied and len(occupied) >= trading.max_positions:
                    rejected = ("达到冻结的同时持仓证券上限；不预用明日卖出名额",)
                else:
                    bar = bars.get(symbol)
                    close = bar.close if bar else None
                    budget = min(
                        available_cash,
                        max(
                            Decimal(0),
                            Decimal(str(account.nav)) * Decimal(str(trading.max_position_fraction))
                            - symbol_budgets[symbol],
                        ),
                    )
                    quantity = (
                        int(
                            (
                                Decimal(str(account.nav))
                                * Decimal(str(trading.max_position_fraction))
                                / Decimal(str(close))
                                / 100
                            ).to_integral_value(rounding=ROUND_DOWN)
                        )
                        * 100
                        if close
                        else 0
                    )
                    if budget <= 0 or quantity <= 0:
                        rejected = ("资金预算或单仓上限不足一个申报单位",)
                    else:
                        condition, reasons = _condition(
                            market,
                            approved.execution,
                            symbol=symbol,
                            side="buy",
                            session=next_session,
                            quantity=quantity,
                            budget=float(budget),
                        )
                        if condition.planned_quantity:
                            state = "pending_entry"
                        elif condition.rules is None:
                            state = "candidate"
                        else:
                            rejected = reasons
                        if not rejected:
                            rejected = reasons
                            selected += 1
                            available_cash -= budget
                            symbol_budgets[symbol] += budget
                            occupied.add(symbol)
        items.append(
            item(
                item_id=signal.signal_id if signal else f"screen:{on}:{symbol}",
                kind="candidate",
                symbol=symbol,
                strategy_version=version,
                signal_id=signal.signal_id if signal else None,
                features=tuple(sorted(signal.features.items())) if signal else (),
                state=state,
                reasons=rejected,
                order=condition,
            )
        )
    status: Literal["ready", "no_candidates", "data_unavailable", "no_approved_strategy"]
    if approved is None:
        status = "no_approved_strategy"
    elif data_reasons or capital_reasons:
        status = "data_unavailable"
    else:
        status = "ready" if signals_found or positions or pending else "no_candidates"
    return DailyPlan(
        planner_fingerprint=planner_fingerprint(),
        request=request,
        status=status,
        reasons=tuple(dict.fromkeys((*approval_reasons, *data_reasons, *capital_reasons))),
        strategy_version=version,
        strategy_family=approved.family if approved else None,
        protocol_id=approved.frozen.protocol_id if approved else None,
        experiment_id=approved.report.experiment_id if approved else None,
        report_id=approved.report.report_id if approved else None,
        report_sha256=sha256(approved.report.model_dump_json().encode()).hexdigest()
        if approved
        else None,
        report_file_sha256=report_file_sha256 if approved else None,
        evidence_kind=approved.report.decision.evidence_kind if approved else None,
        research_fingerprint=approved.report.implementation_fingerprint if approved else None,
        execution_policy_id=approved.execution.policy_id if approved else None,
        selection_policy_id=selection.policy_id if selection else None,
        market_snapshot_id=market.snapshot.snapshot_id if market else None,
        market_input_id=market.snapshot_id if market else None,
        market_manifest=market.snapshot.manifest if market else None,
        market_as_of=market.as_of if market else None,
        sync_failures=market.sync_failures if market else (),
        account=account,
        account_snapshot_id=account.snapshot_id if account else None,
        next_session=next_session,
        ordering_basis=ordering,
        items=tuple(items),
    )
