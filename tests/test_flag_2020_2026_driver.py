"""FLAG 七年 driver 的逐日比较基准。"""

import importlib.util
import inspect
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools" / "flag_2020_2026"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
SPEC = importlib.util.spec_from_file_location(
    "flag_2020_2026_driver_test",
    TOOLS / "replay.py",
)
assert SPEC is not None and SPEC.loader is not None
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)
COMPARE_SPEC = importlib.util.spec_from_file_location(
    "flag_2020_2026_compare_test",
    TOOLS / "compare.py",
)
assert COMPARE_SPEC is not None and COMPARE_SPEC.loader is not None
COMPARE = importlib.util.module_from_spec(COMPARE_SPEC)
COMPARE_SPEC.loader.exec_module(COMPARE)


def test_average_weak_capital_uses_adjusted_entry_even_without_target_price() -> None:
    entry = date(2024, 1, 2)
    days = tuple(entry + timedelta(days=offset) for offset in range(30))
    index = {day: number for number, day in enumerate(days)}
    positions = (
        {
            "date": days[-1],
            "signal_id": "fallback-target-position",
            "entry_date": entry,
            "entry_price": Decimal("4.75"),
            "price": 4.80,
            "valuation_status": "current",
            "market_value_cny": 480,
            "nav_cny": 10000,
        },
    )

    assert DRIVER.average_weak_capital(days, positions, index, {}) == 0
    raw_price_position = positions[0] | {"entry_price": Decimal("10.00")}
    assert DRIVER.average_weak_capital(days, (raw_price_position,), index, {}) == Decimal("0.0016")
    dividend_position = positions[0] | {
        "entry_price": Decimal("23.42"),
        "price": 23.53,
        "market_value_cny": 25883,
        "nav_cny": 150870.04,
    }
    assert DRIVER.average_weak_capital(days, (dividend_position,), index, {}) == 0


def test_average_weak_capital_uses_decimal_equality_for_equal_prices() -> None:
    entry = date(2024, 1, 2)
    days = tuple(entry + timedelta(days=offset) for offset in range(30))
    index = {day: number for number, day in enumerate(days)}
    position = {
        "date": days[-1],
        "signal_id": "equal-cent-position",
        "entry_date": entry,
        "entry_price": Decimal("3.15"),
        "price": 3.15,
        "valuation_status": "current",
        "market_value_cny": 315,
        "nav_cny": 10000,
    }

    assert DRIVER._weak_position_flags(position, index, {}) == (False, True)
    assert DRIVER.average_weak_capital(days, (position,), index, {}) == 0


def test_final_driver_delegates_fallback_actions_to_the_research_core() -> None:
    account = object.__new__(DRIVER.FinalFlagAccount)
    state = SimpleNamespace(fallback=True)
    session = date(2024, 1, 31)

    with patch.object(
        DRIVER._TargetAccount,
        "_adjust_target_for_actions",
        autospec=True,
        return_value="core-result",
    ) as core:
        result = DRIVER.FinalFlagAccount._adjust_target_for_actions(
            account,
            state,
            session,
            900,
            500,
            400,
        )

    assert result == "core-result"
    core.assert_called_once_with(account, state, session, 900, 500, 400)


def test_cold_driver_entry_defaults_to_daily_range() -> None:
    parameter = inspect.signature(DRIVER.run_variant).parameters["opening_fill_basis"]
    assert parameter.default == "daily_range"


def test_h2_comparison_forces_open_known_and_day_strict_label() -> None:
    assert COMPARE.H2_OPENING_FILL_BASIS == "open_known"
    assert COMPARE.H2_COMPARISON_VERSION.endswith("+day_strict")
