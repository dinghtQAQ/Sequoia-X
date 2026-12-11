"""FLAG 七年 driver 的逐日比较基准。"""

import importlib.util
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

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
