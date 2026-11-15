"""日常计划的事前资金分配；历史对照复用同一规则，不读取次日成交。"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from sequoia_x.research.protocol import TradingPolicy


@dataclass(frozen=True)
class EntryAllocation:
    quantity: int = 0
    cash_budget: Decimal = Decimal(0)
    reasons: tuple[str, ...] = ()


class EntryAllocator:
    def __init__(
        self,
        trading: TradingPolicy,
        daily_slots: int,
        *,
        nav: float,
        available_cash: float,
        occupied: set[str],
        recorded_signals: set[str],
        symbol_budgets: dict[str, Decimal],
    ) -> None:
        self.trading = trading
        self.daily_slots = daily_slots
        self.cap = Decimal(str(nav)) * Decimal(str(trading.max_position_fraction))
        self.available_cash = Decimal(str(available_cash))
        self.occupied = set(occupied)
        self.recorded_signals = set(recorded_signals)
        self.symbol_budgets = dict(symbol_budgets)
        self.selected = 0

    def propose(self, symbol: str, signal_id: str, close: float | None) -> EntryAllocation:
        reason = None
        if symbol in self.occupied and self.trading.repeat_signal_policy == "ignore_while_open":
            reason = "已有持仓或待触发订单，忽略重复信号"
        elif signal_id in self.recorded_signals:
            reason = "账户已记录该信号，不重复生成计划"
        elif self.selected >= self.daily_slots:
            reason = "达到冻结的每日入场名额上限"
        elif symbol not in self.occupied and len(self.occupied) >= self.trading.max_positions:
            reason = "达到冻结的同时持仓证券上限；不预用明日卖出名额"
        if reason:
            return EntryAllocation(reasons=(reason,))
        budget = min(
            self.available_cash,
            max(Decimal(0), self.cap - self.symbol_budgets.get(symbol, Decimal(0))),
        )
        quantity = (
            int((self.cap / Decimal(str(close)) / 100).to_integral_value(rounding=ROUND_DOWN)) * 100
            if close
            else 0
        )
        if budget <= 0 or quantity <= 0:
            return EntryAllocation(reasons=("资金预算或单仓上限不足一个申报单位",))
        return EntryAllocation(quantity=quantity, cash_budget=budget)

    def reserve(self, symbol: str, allocation: EntryAllocation) -> None:
        """仅为已保留的条件计划占用预算；申报条件拒绝时不占用。"""
        self.selected += 1
        self.available_cash -= allocation.cash_budget
        self.symbol_budgets[symbol] = (
            self.symbol_budgets.get(symbol, Decimal(0)) + allocation.cash_budget
        )
        self.occupied.add(symbol)
