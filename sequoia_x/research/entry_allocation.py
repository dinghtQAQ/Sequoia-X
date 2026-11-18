"""收盘保留入场请求，集合竞价前一次确定整批买单。"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from .dataset import DailyBar, SecurityState
from .protocol import TradingPolicy
from .replay import ExecutionPolicy, FillAttempt, Signal, quote_open_fill


def cash_amount(value: float | int | Decimal) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class EntryRequest:
    symbol: str
    quantity: int
    budget: Decimal
    reserved_cash: Decimal


def reserve_close_entries(
    signals: Iterable[Signal],
    trading: TradingPolicy,
    daily_slots: int,
    *,
    nav: Decimal,
    available_cash: Decimal,
    universe: Collection[str],
    held: Collection[str],
    pending: Collection[str],
    bars: Mapping[str, DailyBar | None],
    states: Mapping[str, SecurityState | None],
    recorded_signals: Collection[str] = (),
) -> dict[str, EntryRequest | str]:
    """按已确定的顺序保留请求；收盘冻结金额可以小于上限，甚至为零。"""
    budget = cash_amount(nav * Decimal(str(trading.max_position_fraction)))
    pending = set(pending)
    selected = 0
    decisions: dict[str, EntryRequest | str] = {}
    for signal in signals:
        symbol = signal.symbol
        bar, state = bars.get(symbol), states.get(symbol)
        reason = None
        if symbol not in universe:
            reason = "symbol_outside_frozen_universe"
        elif selected >= daily_slots:
            reason = "daily_entry_slots"
        elif trading.repeat_signal_policy == "ignore_while_open" and symbol in held:
            reason = "repeat_signal_while_open"
        elif trading.repeat_signal_policy == "ignore_while_open" and symbol in pending:
            reason = "repeat_signal_pending_entry"
        elif signal.signal_id in recorded_signals:
            reason = "repeat_signal_already_recorded"
        elif bar is None or bar.close is None or bar.price_basis != "raw" or state is None:
            reason = "missing_signal_close_or_state"
        elif not state.listed or state.suspended or bar.status != "trading":
            reason = "signal_session_not_tradable"
        else:
            lots = (budget / Decimal(str(bar.close)) / state.lot_size).to_integral_value(
                rounding=ROUND_DOWN
            )
            quantity = int(lots) * state.lot_size
            if quantity:
                reserved = min(max(Decimal(0), available_cash), budget)
                decisions[signal.signal_id] = EntryRequest(symbol, quantity, budget, reserved)
                available_cash -= reserved
                selected += 1
                pending.add(symbol)
                continue
            reason = "allocation_below_lot"
        decisions[signal.signal_id] = reason
    return decisions


@dataclass(frozen=True)
class EntrySubmission:
    budget: Decimal = Decimal(0)
    quote: FillAttempt | None = None
    reason: str | None = None


def needs_session_rules(quote: FillAttempt) -> bool:
    return quote.submitted_quantity == 0 and quote.reason in {
        "missing_bar_or_state",
        "state_not_yet_known",
        "unknown_price_limit_rule",
        "missing_price_limits",
    }


def prepare_entry_submissions(
    requests: Mapping[str, EntryRequest],
    trading: TradingPolicy,
    execution: ExecutionPolicy,
    *,
    nav: Decimal,
    free_cash: Decimal,
    symbol_values: Mapping[str, Decimal],
    states: Mapping[str, SecurityState | None],
    await_rules: bool = False,
    rejected: Mapping[str, str] | None = None,
) -> dict[str, EntrySubmission]:
    """只回收未用于申报的金额。已有证券和本批实际申报证券共同占用名额。"""
    cap = cash_amount(nav * Decimal(str(trading.max_position_fraction)))
    values = dict(symbol_values)
    submissions: dict[str, EntrySubmission] = {}
    uncertain_symbols: set[str] = set()
    guaranteed_cash = free_cash
    for key, entry in requests.items():
        symbol = entry.symbol
        state = states.get(symbol)
        reason = rejected.get(key) if rejected else None
        if reason is None and symbol not in values and len(values) >= trading.max_positions:
            reason = "max_positions_pre_auction"
        if reason is not None:
            submissions[key] = EntrySubmission(reason=reason)
            free_cash += entry.reserved_cash
            guaranteed_cash += entry.reserved_cash
            continue
        value = values.get(symbol, Decimal(0))
        allocation = min(entry.budget, max(Decimal(0), cap - value))
        budget = min(entry.reserved_cash + free_cash, allocation)
        # 只传入申报规则；整批确认前不读开盘价、成交量或任何成交结果。
        quote = quote_open_fill(None, state, "buy", entry.quantity, float(budget), execution)
        reserved = cash_amount(quote.reserved_cash)
        if await_rules and budget > 0 and needs_session_rules(quote):
            reason = "awaiting_session_rules"
            reserved = budget
        elif uncertain_symbols and quote.submitted_quantity:
            has_slot = (
                symbol in values or len(values.keys() | uncertain_symbols) < trading.max_positions
            )
            if (
                symbol in uncertain_symbols
                or not has_slot
                or reserved > entry.reserved_cash + guaranteed_cash
            ):
                reason = "awaiting_prior_entry_rules"
        if reason is not None:
            submissions[key] = EntrySubmission(reason=reason)
            uncertain_symbols.add(symbol)
            # 区间两端分别假设这笔未申报或用尽可申报金额。
            free_cash += entry.reserved_cash
            guaranteed_cash = max(Decimal(0), guaranteed_cash + entry.reserved_cash - reserved)
            continue
        free_cash += entry.reserved_cash - reserved
        guaranteed_cash += entry.reserved_cash - reserved
        if guaranteed_cash < 0:
            raise ArithmeticError("集合竞价事前预算超配")
        if quote.submitted_quantity:
            values[symbol] = value + reserved
        submissions[key] = EntrySubmission(budget, quote)
    return submissions
