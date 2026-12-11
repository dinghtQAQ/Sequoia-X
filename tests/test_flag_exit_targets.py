from datetime import date, timedelta
from decimal import Decimal

import pytest

from sequoia_x.paper.models import PaperExitTargets
from sequoia_x.planning.exit_targets import (
    FlagExitTarget,
    adjust_flag_exit_target,
    compute_flag_exit_target,
)
from sequoia_x.research.dataset import CorporateAction, DailyBar, DatasetManifest, DatasetSnapshot

SYMBOL = "600001"
SESSIONS = tuple(date(2026, 5, 15) + timedelta(days=index) for index in range(63))
ACQUIRED_ON = SESSIONS[60]


def _snapshot(highs: tuple[float, ...], *, symbol: str = SYMBOL) -> DatasetSnapshot:
    return DatasetSnapshot(
        manifest=DatasetManifest(
            source="synthetic",
            source_version="1",
            universe_id="flag",
            symbols=(symbol,),
            start=SESSIONS[0],
            end=SESSIONS[-1],
            as_of=SESSIONS[-1],
            evidence_kind="synthetic",
        ),
        calendar=SESSIONS,
        bars=tuple(
            DailyBar(
                symbol=symbol, date=session, available_on=session,
                open=9, high=high, low=8, close=9, volume=1_000,
            )
            for session, high in zip(SESSIONS, highs, strict=False)
        ),
    )


def test_targets_interpolate_resistance_strictly_above_actual_fill() -> None:
    snapshot = _snapshot((10.0,) * 56 + (11.0, 13.0, 15.0, 17.0, 999.0, 999.0))

    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=300, lot_size=100,
    )

    assert target.reason is None
    assert (target.lower_price, target.upper_price) == (15.50, 16.70)
    assert (target.lower_quantity, target.upper_quantity) == (100, 200)


def test_q95_on_a_cent_does_not_round_up_an_extra_tick() -> None:
    snapshot = _snapshot((10.0,) * 40 + (11.0,) * 19 + (11.20,))

    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    )

    assert target.upper_unrounded_price == Decimal("11.01")
    assert target.upper_price == 11.01


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("short_calendar", "insufficient_history"),
        ("missing_bar", "missing_history"),
        ("late_bar", "invalid_history"),
        ("adjusted_bar", "invalid_history"),
        ("suspended_bar", "invalid_history"),
        ("no_resistance", "no_resistance_above_entry"),
    ],
)
def test_incomplete_or_unusable_history_keeps_original_exit(change: str, reason: str) -> None:
    snapshot = _snapshot((10.0 if change == "no_resistance" else 12.0,) * 60)
    first_bar = snapshot.bars[0]
    if change == "short_calendar":
        snapshot = snapshot.model_copy(update={"calendar": SESSIONS[1:]})
    elif change == "missing_bar":
        snapshot = snapshot.model_copy(update={"bars": snapshot.bars[1:]})
    elif change in {"late_bar", "adjusted_bar", "suspended_bar"}:
        change_by_kind = {
            "late_bar": {"available_on": SESSIONS[1]},
            "adjusted_bar": {"price_basis": "forward_adjusted"},
            "suspended_bar": {"status": "suspended"},
        }
        bars = (first_bar.model_copy(update=change_by_kind[change]), *snapshot.bars[1:])
        snapshot = snapshot.model_copy(update={"bars": bars})

    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=300, lot_size=100,
    )

    assert target.reason == reason
    assert (target.lower_price, target.upper_price) == (None, None)
    assert (target.lower_quantity, target.upper_quantity) == (0, 0)


def test_known_actions_convert_history_to_entry_basis_and_future_actions_are_ignored() -> None:
    snapshot = _snapshot((25.0,) * 59 + (13.0, 999.0))
    earlier_ex_date = SESSIONS[59]
    split = CorporateAction(
        symbol=SYMBOL, ex_date=earlier_ex_date, available_on=earlier_ex_date,
        cash_per_share=1, share_multiplier=2, pay_date=earlier_ex_date,
    )
    dividend = CorporateAction(
        symbol=SYMBOL, ex_date=ACQUIRED_ON, available_on=ACQUIRED_ON,
        cash_per_share=1, pay_date=ACQUIRED_ON,
    )
    future = CorporateAction(
        symbol=SYMBOL, ex_date=SESSIONS[-1], available_on=ACQUIRED_ON, share_multiplier=3,
    )

    target = compute_flag_exit_target(
        snapshot.model_copy(update={"actions": (split, dividend, future)}),
        symbol=SYMBOL, acquired_on=ACQUIRED_ON, entry_price=10, quantity=100, lot_size=100,
    )

    assert target.reason is None
    assert (target.lower_price, target.upper_price) == (11.00, 11.01)
    assert (target.lower_quantity, target.upper_quantity) == (100, 0)


def test_late_and_unrepresented_corporate_actions_force_a_fallback() -> None:
    late = CorporateAction(
        symbol=SYMBOL, ex_date=ACQUIRED_ON, available_on=SESSIONS[-1], share_multiplier=2,
    )
    snapshot = _snapshot((12.0,) * 60).model_copy(update={"actions": (late,)})
    unsupported = _snapshot((12.0,) * 60, symbol="603826")

    assert compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    ).reason == "corporate_action_not_known_at_entry"
    assert compute_flag_exit_target(
        unsupported, symbol="603826", acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    ).reason == "known_unsupported_corporate_action"


def test_buy_floor_rounds_up_to_cent_and_requires_whole_lots() -> None:
    snapshot = _snapshot((10.02,) * 60)

    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10.01, quantity=200, lot_size=200,
    )
    odd_lot = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10.01, quantity=201, lot_size=200,
    )

    assert (target.lower_price, target.upper_price) == (10.32, 10.62)
    assert (target.lower_quantity, target.upper_quantity) == (200, 0)
    assert odd_lot.reason == "non_lot_entry_quantity"


def test_lower08_scales_the_complete_first_tier_and_keeps_second_tier() -> None:
    snapshot = _snapshot((10.0,) * 40 + (11.0,) * 20)

    original = compute_flag_exit_target(
        snapshot,
        symbol=SYMBOL,
        acquired_on=ACQUIRED_ON,
        entry_price=10,
        quantity=200,
        lot_size=100,
    )
    scaled = compute_flag_exit_target(
        snapshot,
        symbol=SYMBOL,
        acquired_on=ACQUIRED_ON,
        entry_price=10,
        quantity=200,
        lot_size=100,
        lower_target_scale=Decimal("0.8"),
    )

    assert (original.lower_price, original.upper_price) == (11.00, 11.01)
    assert (scaled.lower_price, scaled.upper_price) == (10.80, 11.01)


def test_ex_date_adjusts_only_unfilled_tiers() -> None:
    snapshot = _snapshot((12.0,) * 60)
    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=300, lot_size=100,
    )
    session = SESSIONS[-1]
    action = CorporateAction(
        symbol=SYMBOL, ex_date=session, available_on=session,
        cash_per_share=1, share_multiplier=2, pay_date=session,
    )

    adjusted = adjust_flag_exit_target(
        snapshot.model_copy(update={"actions": (action,)}),
        symbol=SYMBOL, session=session, target=target,
        lower_remaining_quantity=0, upper_remaining_quantity=200, quantity=400, lot_size=100,
    )

    assert adjusted.reason is None
    assert adjusted.reference_price == 4.50
    assert (adjusted.lower_price, adjusted.upper_price) == (5.50, 5.51)
    assert (adjusted.lower_quantity, adjusted.upper_quantity) == (0, 400)


def test_consecutive_dividends_adjust_from_unrounded_targets_after_reload() -> None:
    first, second = SESSIONS[-2:]
    dividends = tuple(
        CorporateAction(
            symbol=SYMBOL, ex_date=session, available_on=session,
            cash_per_share=0.006, pay_date=session,
        )
        for session in (first, second)
    )
    snapshot = _snapshot((12.0,) * 60).model_copy(update={"actions": dividends})
    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=300, lot_size=100,
    )

    assert (target.lower_price, target.upper_price) == (12.00, 12.01)
    first_adjustment = adjust_flag_exit_target(
        snapshot, symbol=SYMBOL, session=first, target=target,
        lower_remaining_quantity=0, upper_remaining_quantity=200, quantity=200, lot_size=100,
    )
    assert (first_adjustment.lower_price, first_adjustment.upper_price) == (12.00, 12.01)

    second_adjustment = adjust_flag_exit_target(
        snapshot, symbol=SYMBOL, session=second,
        target=FlagExitTarget.model_validate_json(first_adjustment.model_dump_json()),
        lower_remaining_quantity=0, upper_remaining_quantity=200, quantity=200, lot_size=100,
    )

    assert second_adjustment.reason is None
    assert (second_adjustment.lower_price, second_adjustment.upper_price) == (11.99, 12.00)
    assert (second_adjustment.lower_quantity, second_adjustment.upper_quantity) == (0, 200)


def test_first_ex_date_uses_prices_before_initial_quote_rounding() -> None:
    session = SESSIONS[-1]
    dividend = CorporateAction(
        symbol=SYMBOL, ex_date=session, available_on=session,
        cash_per_share=0.006, pay_date=session,
    )
    snapshot = _snapshot((12.004,) * 60).model_copy(update={"actions": (dividend,)})
    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    )
    assert (target.lower_price, target.upper_price) == (12.01, 12.02)

    adjusted = adjust_flag_exit_target(
        snapshot, symbol=SYMBOL, session=session, target=target,
        lower_remaining_quantity=100, upper_remaining_quantity=100, quantity=200, lot_size=100,
    )

    assert adjusted.reason is None
    assert (adjusted.lower_price, adjusted.upper_price) == (12.00, 12.01)


def test_paper_target_archive_accepts_legacy_json_and_preserves_unrounded_prices() -> None:
    legacy_payload = {
        "method": "resistance_60_75_95",
        "reference_price": "9.994",
        "lower": {"limit_price": "12.00", "remaining_quantity": 0},
        "upper": {"limit_price": "12.01", "remaining_quantity": 200},
    }
    legacy = PaperExitTargets.model_validate(legacy_payload)
    assert legacy.model_dump(mode="json") == legacy_payload

    saved = PaperExitTargets.model_validate({
        **legacy_payload,
        "lower": {"limit_price": "12.00", "remaining_quantity": 0, "unrounded_price": "11.994"},
        "upper": {"limit_price": "12.01", "remaining_quantity": 200, "unrounded_price": "12.004"},
    })
    loaded = PaperExitTargets.model_validate_json(saved.model_dump_json())

    assert loaded.reference_price == Decimal("9.994")
    assert loaded.lower.unrounded_price == Decimal("11.994")
    assert loaded.upper.unrounded_price == Decimal("12.004")
    assert loaded.remaining_quantity == 200


def test_ex_date_falls_back_if_adjusted_quotes_coincide() -> None:
    session = SESSIONS[-1]
    action = CorporateAction(
        symbol=SYMBOL, ex_date=session, available_on=session,
        cash_per_share=0.015, share_multiplier=2, pay_date=session,
    )
    snapshot = _snapshot((12.0,) * 60).model_copy(update={"actions": (action,)})
    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    )

    adjusted = adjust_flag_exit_target(
        snapshot, symbol=SYMBOL, session=session, target=target,
        lower_remaining_quantity=100, upper_remaining_quantity=100, quantity=400, lot_size=100,
    )

    assert adjusted.reason == "invalid_corporate_action_target"
    assert (adjusted.lower_price, adjusted.upper_price) == (None, None)


@pytest.mark.parametrize(
    ("actions", "quantity", "reason"),
    [
        ((1.5,), 300, "non_lot_or_inconsistent_corporate_action_quantity"),
        ((2.0,), 300, "non_lot_or_inconsistent_corporate_action_quantity"),
        ((2.0, 3.0), 400, "multiple_same_day_share_actions"),
        ((), 300, "unexplained_quantity_change"),
    ],
)
def test_ex_date_falls_back_if_remaining_tiers_cannot_be_reconciled(
    actions: tuple[float, ...], quantity: int, reason: str,
) -> None:
    snapshot = _snapshot((12.0,) * 60)
    target = compute_flag_exit_target(
        snapshot, symbol=SYMBOL, acquired_on=ACQUIRED_ON,
        entry_price=10, quantity=200, lot_size=100,
    )
    session = SESSIONS[-1]
    action_records = tuple(
        CorporateAction(
            symbol=SYMBOL, ex_date=session, available_on=session, share_multiplier=multiplier,
        )
        for multiplier in actions
    )

    adjusted = adjust_flag_exit_target(
        snapshot.model_copy(update={"actions": action_records}),
        symbol=SYMBOL, session=session, target=target,
        lower_remaining_quantity=100, upper_remaining_quantity=100,
        quantity=quantity, lot_size=100,
    )

    assert adjusted.reason == reason
    assert (adjusted.lower_price, adjusted.upper_price) == (None, None)
    assert (adjusted.lower_quantity, adjusted.upper_quantity) == (0, 0)
