"""按策略买入上限申报收盘入场请求，复用研究的限价整手与冻结口径。"""

from collections.abc import Mapping
from decimal import Decimal

from sequoia_x.research.dataset import SecurityState
from sequoia_x.research.entry_allocation import (
    EntryRequest,
    EntrySubmission,
    cash_amount,
    needs_session_rules,
)
from sequoia_x.research.entry_limit_execution import prepare_limited_buy
from sequoia_x.research.protocol import TradingPolicy
from sequoia_x.research.replay import ExecutionPolicy, FillAttempt, quote_open_fill

_INSUFFICIENT_CASH = "insufficient_cash_at_limit_or_lot"


def _limited_quote(
    state: SecurityState | None,
    entry: EntryRequest,
    budget: Decimal,
    strategy_limit: Decimal,
    execution: ExecutionPolicy,
) -> tuple[Decimal, FillAttempt]:
    if cash_amount(strategy_limit) == strategy_limit:
        return prepare_limited_buy(state, entry.quantity, budget, strategy_limit, execution)
    # 非分价格不能成为报单上限；仍先跑一遍市场规则检查，缺规则时照旧等待。
    quote = quote_open_fill(None, state, "buy", entry.quantity, 0, execution)
    if quote.reason == _INSUFFICIENT_CASH:
        quote = quote.model_copy(update={"reason": "unsupported_limit_price_tick"})
    return Decimal(0), quote


def prepare_capped_entry_submissions(
    requests: Mapping[str, EntryRequest],
    trading: TradingPolicy,
    execution: ExecutionPolicy,
    *,
    nav: Decimal,
    free_cash: Decimal,
    symbol_values: Mapping[str, Decimal],
    states: Mapping[str, SecurityState | None],
    buy_limits: Mapping[str, Decimal],
    await_rules: bool = False,
    rejected: Mapping[str, str] | None = None,
) -> dict[str, EntrySubmission]:
    """只回收未用于申报的金额；整批在开盘撮合前按策略上限一次确定。"""
    cap = cash_amount(nav * Decimal(str(trading.max_position_fraction)))
    values = dict(symbol_values)
    submissions: dict[str, EntrySubmission] = {}
    uncertain_symbols: set[str] = set()
    guaranteed_cash = free_cash
    for key, entry in requests.items():
        if key not in buy_limits:
            raise ValueError(f"{entry.symbol} 缺少策略买入上限")
        strategy_limit = Decimal(str(buy_limits[key]))
        if not strategy_limit.is_finite() or strategy_limit <= 0:
            raise ValueError(f"{entry.symbol} 的策略买入上限必须为正数")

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
        _, quote = _limited_quote(state, entry, budget, strategy_limit, execution)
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
