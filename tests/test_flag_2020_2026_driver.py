"""FLAG 七年 driver 的逐日比较基准。"""

import importlib.util
import inspect
import json
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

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


def test_final_account_open_known_keeps_603277_fill_when_only_later_high_changes() -> None:
    from sequoia_x.research.dataset import DatasetSnapshot

    symbol = "603277"
    calendar = (date(2024, 12, 9), date(2024, 12, 10))
    rule = DRIVER.EntryRule(
        kind="next_open_limit",
        wait_sessions=1,
        limit_price_cny=Decimal("15.55"),
    )
    selection = DRIVER.PortfolioPolicy(
        daily_entry_slots=1,
        selection="symbol_order",
        seed=7,
    )

    def replay(high: float, opening_fill_basis: str | None):
        snapshot = DatasetSnapshot.model_validate(
            {
                "manifest": {
                    "source": "controlled-603277-opening-basis",
                    "source_version": "1",
                    "universe_id": "controlled-603277-opening-basis",
                    "symbols": (symbol,),
                    "start": calendar[0],
                    "end": calendar[-1],
                    "as_of": calendar[-1],
                    "evidence_kind": "synthetic",
                    "universe_complete": True,
                    "states_complete": True,
                    "actions_complete": True,
                    "calendar_complete": True,
                },
                "calendar": calendar,
                "bars": (
                    {
                        "symbol": symbol,
                        "date": calendar[0],
                        "available_on": calendar[0],
                        "open": 15.00,
                        "high": 15.10,
                        "low": 14.90,
                        "close": 15.00,
                        "volume": 1_000_000,
                    },
                    {
                        "symbol": symbol,
                        "date": calendar[1],
                        "available_on": calendar[1],
                        "open": 15.20,
                        "high": high,
                        "low": 15.00,
                        "close": 15.10,
                        "volume": 1_000_000,
                    },
                ),
                "states": tuple(
                    {
                        "symbol": symbol,
                        "effective_date": session,
                        "available_on": session,
                        "listed": True,
                        "suspended": False,
                        "is_st": False,
                        "board": "SSE_MAIN",
                        "lot_size": 100,
                        "limit_rule": "bounded",
                        "limit_up": 17.11,
                        "limit_down": 14.00,
                    }
                    for session in calendar
                ),
                "actions": (),
            }
        )
        frozen = DRIVER.make_protocol(
            snapshot,
            selection,
            entry_rule=rule,
            comparison_version="none-descriptive-baseline",
        )
        trading = frozen.protocol.trading.model_copy(
            update={"initial_capital": 110000, "max_position_fraction": 0.2}
        )
        protocol = frozen.protocol.model_copy(update={"trading": trading})
        frozen = frozen.model_copy(update={"protocol": protocol})
        kwargs = {} if opening_fill_basis is None else {
            "opening_fill_basis": opening_fill_basis,
        }
        return DRIVER.FinalFlagAccount(
            snapshot,
            frozen,
            DRIVER.EXECUTION,
            selection,
            DRIVER.DateWindow(start=calendar[0], end=calendar[-1]),
            calendar,
            (DRIVER.Signal(symbol=symbol, signal_date=calendar[0]),),
            (),
            entry_rule=rule,
            **kwargs,
        ).run()

    cold_original = replay(15.20, None)
    cold_later_high = replay(15.23, None)
    open_known_original = replay(15.20, "open_known")
    open_known_later_high = replay(15.23, "open_known")

    cold_attempt = cold_original.fills[0]
    assert cold_attempt.reason == "slipped_price_outside_observed_range"
    assert cold_attempt.quantity == 0
    assert cold_later_high.fills[0].quantity == 1400
    for result in (open_known_original, open_known_later_high):
        attempt = result.fills[0]
        assert attempt.quantity == 1400
        assert attempt.market_price == 15.2
        assert attempt.price == 15.22
        assert attempt.gross == 21308.0
        assert attempt.commission == 6.39
        assert attempt.transfer_fee == 0.21
        assert attempt.slippage_cost == 28.0
        assert attempt.cash_delta == -21314.60


def test_h2_comparison_forces_open_known_and_day_strict_label() -> None:
    assert COMPARE.H2_OPENING_FILL_BASIS == "open_known"
    assert COMPARE.H2_COMPARISON_VERSION.endswith("+day_strict")


def test_h2_protocols_keep_the_fair_baseline_and_candidate_relationships() -> None:
    snapshot = SimpleNamespace(
        snapshot_id="flag-h2-protocol-test-snapshot",
        manifest=SimpleNamespace(
            universe_id="flag-h2-protocol-test",
            end=date(2026, 12, 10),
        )
    )
    selection = COMPARE.replay.PortfolioPolicy(
        daily_entry_slots=COMPARE.replay.REFERENCE.selection.daily_entry_slots,
        selection=COMPARE.RANK,
        seed=COMPARE.replay.REFERENCE.selection.seed,
    )

    protocols = {}
    for name in ("day_strict", "day_strict_reduce_up"):
        variant = next(item for item in COMPARE.VARIANTS if item["name"] == name)
        protocols[name] = COMPARE.replay.make_protocol(
            snapshot,
            selection,
            strategy_version=variant["strategy_version"],
            comparison_version=COMPARE.comparison_version_for(variant),
        ).protocol

    baseline = protocols["day_strict"]
    candidate = protocols["day_strict_reduce_up"]
    assert baseline.strategy_version != baseline.comparison_version
    assert baseline.comparison_version == "none-descriptive-baseline"
    assert candidate.strategy_version != candidate.comparison_version
    assert candidate.comparison_version == baseline.strategy_version


@pytest.mark.parametrize(("selection", "expected", "count"), [
    ("original", "daily_range", 1), ("h2", "open_known", 8), ("both", "mixed", 9),
])
def test_compare_passes_and_records_the_opening_basis_for_each_variant(
    tmp_path, monkeypatch, selection, expected, count,
):
    (tmp_path / "market.sqlite").touch()
    (tmp_path / "scan.json").touch()
    output = tmp_path / "out"
    names = [
        variant["name"] for variant in COMPARE.VARIANTS
        if selection == "both" or (variant["name"] == "open_baseline") == (selection == "original")
    ]
    monkeypatch.setattr(sys, "argv", [
        "compare.py",
        "--data-dir",
        str(tmp_path),
        "--out-root",
        str(output),
        "--only",
        ",".join(names),
    ])
    opening_bases = {}

    def run_variant(data_dir, variant_out, *, opening_fill_basis, return_context, **kwargs):
        opening_bases[variant_out.name] = opening_fill_basis
        summary = {"opening_fill_basis": opening_fill_basis}
        return (summary, None, None, None) if return_context else summary

    monkeypatch.setattr(COMPARE.replay, "run_variant", run_variant)
    monkeypatch.setattr(COMPARE, "compare_flag_rankings", lambda *args: [])
    monkeypatch.setattr(COMPARE, "summary_row", lambda variant, *args: {"name": variant["name"]})
    monkeypatch.setattr(COMPARE, "acceptance", lambda *args: {})
    monkeypatch.setattr(COMPARE, "write_report", lambda *args, **kwargs: None)

    COMPARE.main()

    assert len(names) == count
    assert opening_bases == {
        name: "daily_range" if name == "open_baseline" else "open_known" for name in names
    }
    manifest = json.loads((output / "comparison_summary.json").read_text())
    assert manifest["opening_fill_basis"] == expected
    assert {
        name: row["opening_fill_basis"] for name, row in manifest["variants"].items()
    } == opening_bases
