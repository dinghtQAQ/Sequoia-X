"""生成可复算的收盘后单策略计划，不读取实时行情或发出交易。"""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from sequoia_x.research.dataset import DailyBar, DatasetSnapshot, SecurityState, audit_dataset
from sequoia_x.research.entry_allocation import (
    EntryRequest,
    cash_amount,
    needs_session_rules,
    prepare_entry_submissions,
    reserve_close_entries,
)
from sequoia_x.research.flag import replay_flag_signals
from sequoia_x.research.registry import ResearchRegistry
from sequoia_x.research.replay import (
    ExecutionPolicy,
    Signal,
    apply_corporate_actions,
    quote_open_fill,
    replay_ma_signals,
    signal_frame,
)
from sequoia_x.research.statistics import BaselineReport

from .approval import ApprovedExit, ApprovedStrategy, resolve_exit, resolve_strategy
from .models import (
    SELL_FEE_RULE,
    AccountOrder,
    AccountSnapshot,
    ConditionalOrder,
    DailyPlan,
    MarketSnapshot,
    PlanItem,
    PlanRequest,
)

MARKET_ZONE = ZoneInfo("Asia/Shanghai")
OPENING_AUCTION_START = time(9, 15)  # 当前仅支持 SSE_MAIN 的开盘集合竞价。
EXIT_RULE = "实际入场为第1个市场交易日；第60日收盘后，下一交易日开盘限价退出；受阻逐日重试，遵守T+1"
INVALIDATION = (
    "核实申报日证券状态、原始涨跌停价格、数量单位及费用，否则不申报",
    "只在指定交易日开盘申报；买单未成交或部分成交余量当日失效，不自动延期",
    "开盘涨停不假设买入，开盘跌停不假设卖出；停牌、资金或容量不足不虚构成交",
    "持仓或订单快照变化、信号撤销或数据修订时重新冻结计划，不能覆盖历史",
)
SELL_FEE_INVALIDATION = (
    "成交价、费用和成交数量在撮合前未知；" + SELL_FEE_RULE
)
ENTRY_REJECTION = {
    "repeat_signal_while_open": "已有持仓，忽略重复信号",
    "repeat_signal_pending_entry": "已有待触发订单，忽略重复信号",
    "repeat_signal_already_recorded": "账户已记录该信号，不重复生成计划",
    "daily_entry_slots": "达到冻结的每日入场名额上限",
    "allocation_below_lot": "单仓上限不足一个申报单位",
    "risk_warning_rules_not_supported": "申报日为风险警示证券，当前规则不申报",
    "insufficient_cash_at_limit_or_lot": "资金预算或单仓上限不足一个申报单位（含费用）",
    "max_positions_pre_auction": "达到冻结的同时持仓证券上限；未使用同批卖出的名额",
    "awaiting_session_rules": "待核实申报日原始价格边界与申报规则",
    "awaiting_prior_entry_rules": "前序候选规则待核实，尚不能确定本股可用资金及持仓名额",
}
EntryCondition = tuple[
    Literal["candidate", "pending_entry", "invalidated"], tuple[str, ...], ConditionalOrder | None
]


@dataclass(frozen=True)
class Observation:
    signal: Signal | None
    reasons: tuple[str, ...]
    data_ready: bool


def planner_fingerprint() -> str:
    root = Path(__file__).parent
    names = ("models.py", "approval.py", "daily.py", "reporting.py", "store.py", "__main__.py")
    paths = [root / name for name in names] + [root.parent / "research" / "entry_allocation.py"]
    return sha256(b"".join(path.read_bytes() for path in paths)).hexdigest()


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


def _next_market_session(market: MarketSnapshot | None, on: date) -> date | None:
    return next((day for day in market.snapshot.calendar if day > on), None) if market else None


def _pre_open_cutoff(request: PlanRequest, session: date | None) -> bool:
    local = request.data_cutoff.astimezone(MARKET_ZONE)
    return local.date() == session and local.time() < OPENING_AUCTION_START


def _rules_date(market: MarketSnapshot) -> date:
    return (market.rules_as_of or market.as_of).astimezone(MARKET_ZONE).date()


def _market_time_reasons(request: PlanRequest, market: MarketSnapshot | None) -> list[str]:
    on = request.signal_date
    close = datetime.combine(on, time(15), MARKET_ZONE)
    reasons = []
    local = request.data_cutoff.astimezone(MARKET_ZONE)
    if not (local.date() == on and local >= close) and not _pre_open_cutoff(
        request, _next_market_session(market, on)
    ):
        reasons.append("截止时间须为信号日收盘后或下一交易日开盘集合竞价前（Asia/Shanghai）")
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
        if market.rules_as_of and market.rules_as_of > request.data_cutoff:
            reasons.append("申报规则来源时间晚于计划截止")
        if any(bar.date > on for bar in snapshot.bars):
            reasons.append("信号快照包含信号日之后的行情")
    return reasons


def _market_input_reasons(
    request: PlanRequest,
    market: MarketSnapshot | None,
    approved: ApprovedStrategy | None,
) -> list[str]:
    on = request.signal_date
    reasons = []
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
    return reasons


def _position_values(
    market: MarketSnapshot | None,
    account: AccountSnapshot | None,
    on: date,
    *,
    session: date | None = None,
    closing_account: AccountSnapshot | None = None,
) -> tuple[dict[str, Decimal], list[str]]:
    if not market or not account or not account.positions:
        return {}, []
    snapshot = market.snapshot
    closes = {
        bar.symbol: Decimal(str(bar.close))
        for bar in snapshot.bars_as_of(on)
        if bar.date == on
        and bar.price_basis == "raw"
        and bar.status == "trading"
        and bar.close is not None
    }
    before = (
        {(position.symbol, position.signal_id): position for position in closing_account.positions}
        if closing_account
        else {}
    )
    actions = [action for action in snapshot.actions if action.ex_date == session]
    ex_symbols = {action.symbol for action in actions}
    rules_date = _rules_date(market)
    unverified = {action.symbol for action in actions if action.available_on > rules_date}
    values: dict[str, Decimal] = defaultdict(Decimal)
    reasons = []
    for position in account.positions:
        symbol = position.symbol
        price = closes.get(symbol, Decimal(0))
        if session and symbol in ex_symbols:
            prior = before.get((symbol, position.signal_id))
            if prior and symbol not in unverified:
                adjusted = apply_corporate_actions(snapshot, symbol, session, prior.quantity)
                if adjusted.quantity == position.quantity and not adjusted.reasons:
                    values[symbol] += adjusted.carry_market_value(
                        cash_amount(price * prior.quantity)
                    )
                    continue
            reasons.append(f"{symbol}：申报前持仓与已核实的除权除息记录不符")
            continue
        values[symbol] += cash_amount(price * position.quantity)
    return dict(values), reasons


def _account_input_reasons(
    request: PlanRequest,
    market: MarketSnapshot | None,
    account: AccountSnapshot | None,
    account_date: date,
    known_values: dict[str, Decimal],
) -> list[str]:
    on = request.signal_date
    close = datetime.combine(on, time(15), MARKET_ZONE)
    reasons = []
    if account is None:
        reasons.append("缺少明确的当前持仓/订单快照，不能假定空仓")
    else:
        if not account.complete or not close <= account.as_of <= request.data_cutoff:
            reasons.append("账户快照未声明完整、已过期或越过截止时间")
        if account.as_of.astimezone(MARKET_ZONE).date() != account_date:
            reasons.append("账户快照与所需交易日不一致")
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
            marked = sum(known_values.values(), Decimal(0))
            if cash_amount(account.available_cash) + marked > cash_amount(account.nav) + Decimal(
                "0.01"
            ):
                reasons.append("账户可用现金与已知持仓市值超过声明净值，须核对快照")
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


def _next_session_rules(market: MarketSnapshot, session: date | None) -> dict[str, SecurityState]:
    as_of = _rules_date(market)
    return {
        rule.symbol: rule
        for rule in market.next_session_rules
        if rule.effective_date == session and rule.available_on <= as_of
    }


def _exit_condition(
    market: MarketSnapshot,
    execution: ExecutionPolicy,
    *,
    symbol: str,
    session: date | None,
    quantity: int,
    fee_cash: float = 0,
    acquired_on: date | None = None,
) -> tuple[ConditionalOrder, tuple[str, ...]]:
    state = _next_session_rules(market, session).get(symbol)
    reasons = []
    price_low = price_high = limit = None
    planned = 0
    if state is None:
        reasons.append("待核实申报日原始价格边界与申报规则；未就绪前不申报")
    elif quantity > 0:
        preview = quote_open_fill(
            None,
            state,
            "sell",
            quantity,
            fee_cash,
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
        side="sell",
        session=session,
        trigger=EXIT_RULE,
        valid_until=session,
        minimum_price=price_low,
        maximum_price=price_high,
        limit_price=limit,
        rules_source=market.rules_source if state else None,
        rules=state,
        requested_quantity=quantity,
        planned_quantity=planned,
        cash_budget=0,
        invalidation=(*INVALIDATION, SELL_FEE_INVALIDATION),
    ), tuple(reasons)


def _entry_conditions(
    signals: list[Signal],
    market: MarketSnapshot,
    account: AccountSnapshot,
    approved: ApprovedStrategy,
    bars: dict[str, DailyBar],
    on: date,
    session: date | None,
    submission_account: AccountSnapshot | None,
    position_values: dict[str, Decimal],
) -> dict[str, EntryCondition]:
    trading = approved.frozen.protocol.trading
    snapshot = market.snapshot
    pending = _pending_buys(account, on)
    close = reserve_close_entries(
        signals,
        trading,
        approved.selection.daily_entry_slots,
        nav=cash_amount(account.nav),
        available_cash=cash_amount(account.available_cash),
        universe=snapshot.manifest.symbols,
        held={position.symbol for position in account.positions},
        pending={order.symbol for order in pending},
        recorded_signals=_account_signals(account),
        bars=bars,
        states={signal.symbol: snapshot.state_at(signal.symbol, on) for signal in signals},
    )
    current = submission_account or account
    active_buys = _pending_buys(current, on)
    held = {position.symbol for position in current.positions}
    pending_symbols = {order.symbol for order in active_buys}
    recorded = _account_signals(current)
    free_cash = cash_amount(current.available_cash)
    entries: dict[str, EntryRequest] = {}
    rejected: dict[str, str] = {}
    for key, entry in close.items():
        if isinstance(entry, str):
            continue
        reserved = min(free_cash, entry.reserved_cash)
        entries[key] = replace(entry, reserved_cash=reserved)
        free_cash -= reserved
        if key in recorded:
            rejected[key] = "repeat_signal_already_recorded"
        elif trading.repeat_signal_policy == "ignore_while_open":
            if entry.symbol in held:
                rejected[key] = "repeat_signal_while_open"
            elif entry.symbol in pending_symbols:
                rejected[key] = "repeat_signal_pending_entry"
    values: dict[str, Decimal] = defaultdict(Decimal, position_values)
    for order in active_buys:
        values[order.symbol] += cash_amount(order.cash_budget or 0)
    rules = _next_session_rules(market, session)
    submissions = prepare_entry_submissions(
        entries,
        trading,
        approved.execution,
        nav=cash_amount(current.nav),
        free_cash=free_cash,
        symbol_values=values,
        states=rules,
        await_rules=submission_account is None,
        rejected=rejected,
    )

    result: dict[str, EntryCondition] = {}
    for key, entry in close.items():
        if isinstance(entry, str):
            result[key] = ("invalidated", (ENTRY_REJECTION.get(entry, entry),), None)
            continue
        submission = submissions[key]
        quote = submission.quote
        rule = rules.get(entry.symbol)
        sent = quote is not None and quote.submitted_quantity > 0
        state: Literal["candidate", "pending_entry", "invalidated"]
        reasons: tuple[str, ...]
        if sent:
            state = "pending_entry"
            reasons = ()
        else:
            reason = submission.reason or (quote.reason if quote else "awaiting_session_rules")
            if quote and needs_session_rules(quote):
                reason = "awaiting_session_rules"
            waiting = reason in ("awaiting_session_rules", "awaiting_prior_entry_rules")
            state = "candidate" if waiting else "invalidated"
            reasons = (ENTRY_REJECTION.get(reason, "申报条件未通过：" + reason),)
            if waiting and submission_account:
                reasons += ("申报前仍缺规则，本批不申报该证券",)
        condition = ConditionalOrder(
            side="buy",
            session=session,
            trigger="信号后下一市场交易日开盘限价入场",
            valid_until=session,
            minimum_price=rule.limit_down if sent and rule else None,
            maximum_price=rule.limit_up if sent and rule else None,
            limit_price=quote.limit_price if sent and quote else None,
            rules_source=market.rules_source if rule else None,
            rules=rule,
            requested_quantity=entry.quantity,
            planned_quantity=quote.submitted_quantity if quote else 0,
            cash_budget=float(entry.budget),
            close_reserved_cash=float(entry.reserved_cash),
            submission_reserved_cash=(
                None if state == "candidate" else (quote.reserved_cash if quote else 0)
            ),
            invalidation=INVALIDATION,
        )
        result[key] = (state, reasons, condition)
    return result


def _account_signals(account: AccountSnapshot) -> set[str]:
    return {position.signal_id for position in account.positions} | {
        order.signal_id for order in account.orders
    }


def _pending_buys(account: AccountSnapshot, on: date) -> list[AccountOrder]:
    return [
        order
        for order in account.orders
        if order.side == "buy" and order.status == "pending" and order.valid_on > on
    ]


def generate_plan(
    registry: ResearchRegistry,
    request: PlanRequest,
    *,
    market: MarketSnapshot | None,
    account: AccountSnapshot | None,
    submission_account: AccountSnapshot | None = None,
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
    if submission_account:
        submission_account = AccountSnapshot.model_validate_json(
            submission_account.model_dump_json()
        )
    approved, approval_reasons = resolve_strategy(registry, request, report)
    on = request.signal_date
    next_session = _next_market_session(market, on)
    clock_reasons = _market_time_reasons(request, market)
    position_values, _ = _position_values(market, account, on)
    data_reasons = [
        *input_errors,
        *clock_reasons,
        *_market_input_reasons(request, market, approved),
        *_account_input_reasons(request, market, account, on, position_values),
    ]
    if next_session and _pre_open_cutoff(request, next_session):
        position_values, value_reasons = _position_values(
            market, submission_account, on, session=next_session, closing_account=account
        )
        account_reasons = _account_input_reasons(
            request, market, submission_account, next_session, position_values
        )
        data_reasons.extend(
            "申报前账户：" + reason for reason in (*value_reasons, *account_reasons)
        )
        if account and submission_account and account.account_id != submission_account.account_id:
            data_reasons.append("收盘账户与申报前账户的账户标识不一致")
    elif submission_account:
        data_reasons.append("申报前账户只用于下一交易日开盘集合竞价前的计划修订")
    current_account = submission_account or account
    capital_reasons = (
        *_capital_reasons(account, approved, on),
        *_capital_reasons(submission_account, approved, on),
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
    signals = [observation.signal for observation in observations.values() if observation.signal]
    if selection:
        signals = selection.ordered_signals(signals, on)
    candidates = [signal.symbol for signal in signals]
    candidates.extend(
        sorted(symbol for symbol, observation in observations.items() if not observation.signal)
    )
    entry_conditions = (
        _entry_conditions(
            signals,
            market,
            account,
            approved,
            bars,
            on,
            next_session,
            submission_account,
            position_values,
        )
        if not blocked and approved and market and account
        else {}
    )
    same_batch_buy_freeze = sum(
        (
            cash_amount(order.submission_reserved_cash)
            for state, _, order in entry_conditions.values()
            if state == "pending_entry" and order and order.submission_reserved_cash is not None
        ),
        Decimal(0),
    )
    sell_fee_deficit_cash = max(
        Decimal(0),
        cash_amount(current_account.available_cash if current_account else 0)
        - same_batch_buy_freeze,
    )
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

    positions = current_account.positions if current_account else ()
    orders = current_account.orders if current_account else ()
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
            condition, reasons = _exit_condition(
                market,
                exit_contract.execution,
                symbol=position.symbol,
                session=next_session,
                quantity=remaining,
                fee_cash=float(sell_fee_deficit_cash),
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
    signals_found = 0
    for symbol in candidates:
        signal = observations[symbol].signal
        rejected = observations[symbol].reasons
        state: Literal["candidate", "pending_entry", "invalidated"] = "invalidated"
        condition = None
        if signal:
            signals_found += 1
            rejected = (*data_reasons, *capital_reasons, *approval_reasons) if blocked else ()
            if signal.signal_id in entry_conditions:
                state, rejected, condition = entry_conditions[signal.signal_id]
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
        rules_as_of=market.rules_as_of if market else None,
        submission_account=submission_account,
        shared_sell_fee_deficit_cash=(
            float(sell_fee_deficit_cash)
            if any(item.order and item.order.side == "sell" for item in items)
            else None
        ),
    )
