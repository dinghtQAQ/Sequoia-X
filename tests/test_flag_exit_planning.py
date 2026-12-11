import json
from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from sequoia_x.planning import daily
from sequoia_x.planning.daily import exit_planner_fingerprint, generate_plan
from sequoia_x.planning.models import (
    AccountOrder,
    AccountPosition,
    AccountSnapshot,
    FrozenPlan,
    PlanRequest,
    TargetExitProjection,
    TargetExitTier,
)
from sequoia_x.planning.operator_selection import FLAG_REBOUND, OperatorPolicy, OperatorReference
from sequoia_x.planning.reporting import render_plan
from sequoia_x.research.dataset import CorporateAction
from tests.test_flag_rebound_operation import CALENDAR, SIGNAL, STUDY, SYMBOL, market_for
from tests.test_planning import ZONE, account_for


def test_target_projection_rejects_equal_quotes():
    with pytest.raises(ValueError, match="按目标价升序"):
        TargetExitProjection(
            lower=TargetExitTier(price=10.34, remaining_quantity=100),
            upper=TargetExitTier(price=10.34, remaining_quantity=100),
        )


def position_for(**changes):
    return AccountPosition(
        **{
            "position_id": "lot",
            "symbol": SYMBOL,
            "strategy_version": FLAG_REBOUND.strategy_version,
            "signal_id": "filled-signal",
            "signal_date": CALENDAR[SIGNAL],
            "acquired_on": CALENDAR[SIGNAL + 1],
            "quantity": 300,
            "available_quantity": 300,
            "target_exit": TargetExitProjection(
                lower=TargetExitTier(price=8, remaining_quantity=100),
                upper=TargetExitTier(price=19, remaining_quantity=200),
            ),
            **changes,
        }
    )


def plans_for(
    position,
    *,
    index=SIGNAL + 1,
    orders=(),
    submission_position=None,
    submission_orders=None,
    rules=None,
    version: str | None = FLAG_REBOUND.strategy_version,
    market=None,
):
    market = market if market is not None else market_for(index)
    session = CALENDAR[index + 1]
    account = account_for(as_of=market.as_of, positions=(position,), orders=orders, nav=110000)
    request = PlanRequest(
        study_id=STUDY, signal_date=market.as_of.date(), data_cutoff=market.as_of
    )
    closing = generate_plan(
        None, request, market=market, account=account, target_exit_strategy_version=version
    )
    cutoff = datetime.combine(session, time(9), ZONE)
    submission = account_for(
        as_of=cutoff,
        positions=(submission_position or position,),
        orders=orders if submission_orders is None else submission_orders,
        nav=110000,
    )
    if rules:
        market = market.model_copy(
            update={
                "rules_as_of": cutoff,
                "next_session_rules": (market.next_session_rules[0].model_copy(update=rules),),
            }
        )
    revised = generate_plan(
        None,
        request.model_copy(update={"data_cutoff": cutoff}),
        market=market,
        account=account,
        submission_account=submission,
        closing_plan=closing,
        target_exit_strategy_version=version,
    )
    return closing, revised


def exits(plan):
    return [
        (item, item.order) for item in plan.items if item.kind == "position" and item.order
    ]


def test_first_eligible_auction_uses_stable_target_orders_with_verified_limits():
    closing, revised = plans_for(position_for())

    assert closing.status == revised.status == "ready"
    assert [item.item_id for item, _ in exits(closing)] == [
        item.item_id for item, _ in exits(revised)
    ] == ["position-target:lower:lot", "position-target:upper:lot"]
    assert [order.planned_quantity for _, order in exits(closing)] == [0, 0]
    assert [
        (order.target_tier, order.limit_price, order.planned_quantity)
        for _, order in exits(revised)
    ] == [("lower", 9, 100), ("upper", 19, 200)]
    assert all(order.session == CALENDAR[SIGNAL + 2] for _, order in exits(revised))
    assert revised.shared_sell_fee_deficit_cash == 100000
    text = render_plan(
        FrozenPlan(plan_id=revised.plan_id, revision=1, parent_id=None, plan=revised)
    )
    assert "下档目标价：8.00 元" in text
    assert "上档目标价：19.00 元" in text


def test_projected_position_enables_targets_without_a_second_version_switch():
    _, revised = plans_for(position_for(), version=None)
    assert revised.target_exit_strategy_version == FLAG_REBOUND.strategy_version
    assert [(order.target_tier, order.planned_quantity) for _, order in exits(revised)] == [
        ("lower", 100), ("upper", 200)
    ]


def test_pre_open_keeps_targets_when_account_snapshot_drops_the_projection():
    position = position_for()
    _, revised = plans_for(
        position,
        version=None,
        submission_position=position_for(target_exit=None),
    )
    assert revised.target_exit_strategy_version == FLAG_REBOUND.strategy_version
    assert all(order.planned_quantity == 0 for _, order in exits(revised))


@pytest.mark.parametrize(
    ("rule_changes", "quantities", "diagnostic"),
    [
        ({"limit_up": 18.50}, [100, 0], "高于申报日涨停价"),
        ({"suspended": True}, [0, 0], "not_tradable"),
        ({"limit_rule": "unknown"}, [0, 0], "unknown_price_limit_rule"),
    ],
)
def test_unknown_or_unusable_next_session_rules_never_submit(
    rule_changes, quantities, diagnostic
):
    _, revised = plans_for(position_for(), rules=rule_changes)
    assert [order.planned_quantity for _, order in exits(revised)] == quantities
    assert diagnostic in " ".join(exits(revised)[-1][0].reasons)


def test_other_signal_orders_do_not_consume_tier_availability():
    position = position_for(
        quantity=500,
        available_quantity=250,
        target_exit=TargetExitProjection(
            lower=TargetExitTier(price=11, remaining_quantity=250),
            upper=TargetExitTier(price=13, remaining_quantity=250),
        ),
    )
    lower = AccountOrder(
        order_id="existing-lower",
        symbol=SYMBOL,
        strategy_version=position.strategy_version,
        signal_id=position.signal_id,
        signal_date=position.signal_date,
        side="sell",
        valid_on=CALENDAR[SIGNAL + 2],
        quantity=100,
        status="pending",
        target_tier="lower",
    )
    other = lower.model_copy(update={
        "order_id": "unrelated-sell", "signal_id": "different", "quantity": 400
    })
    _, revised = plans_for(position, submission_orders=(lower, other))

    assert [
        (order.target_tier, order.requested_quantity, order.planned_quantity)
        for _, order in exits(revised)
    ] == [("lower", 150, 100), ("upper", 150, 100)]

    _, ambiguous = plans_for(
        position, submission_orders=(lower.model_copy(update={"target_tier": None}),)
    )
    assert not exits(ambiguous)
    assert any("未覆盖的可卖余量" in reason for item in ambiguous.items for reason in item.reasons)


def test_only_full_liquidation_submits_a_position_below_one_lot():
    position = position_for(
        quantity=50,
        available_quantity=50,
        target_exit=TargetExitProjection(
            lower=TargetExitTier(price=11, remaining_quantity=0),
            upper=TargetExitTier(price=13, remaining_quantity=50),
        ),
    )
    _, revised = plans_for(position)
    (_, upper) = exits(revised)[0]
    assert (upper.target_tier, upper.planned_quantity) == ("upper", 50)

    _, locked = plans_for(position, submission_position=position_for(
        quantity=50, available_quantity=40, target_exit=position.target_exit
    ))
    (_, upper) = exits(locked)[0]
    assert upper.planned_quantity == 0


def test_target_orders_use_one_fee_balance_after_the_same_batch_buy_freeze():
    market = market_for(SIGNAL + 1, close=18.024)
    other_symbol = "600002"
    snapshot = market.snapshot
    market = market.model_copy(update={
        "snapshot": snapshot.model_copy(update={
            "manifest": snapshot.manifest.model_copy(update={"symbols": (SYMBOL, other_symbol)}),
            "bars": (*snapshot.bars, *(
                bar.model_copy(update={"symbol": other_symbol}) for bar in snapshot.bars
            )),
            "states": (*snapshot.states, *(
                rule.model_copy(update={"symbol": other_symbol}) for rule in snapshot.states
            )),
        }),
        "next_session_rules": (
            *market.next_session_rules,
            market.next_session_rules[0].model_copy(update={"symbol": other_symbol}),
        ),
    })
    _, revised = plans_for(position_for(), market=market)

    assert revised.status == "ready", revised.reasons
    (buy,) = [item.order for item in revised.items if item.order and item.order.side == "buy"]
    assert buy.submission_reserved_cash and buy.submission_reserved_cash > 0
    assert revised.shared_sell_fee_deficit_cash == pytest.approx(
        100000 - buy.submission_reserved_cash
    )
    assert [(order.planned_quantity, order.cash_budget) for _, order in exits(revised)] == [
        (100, 0), (200, 0)
    ]


def test_unavailable_target_is_visible_and_day_sixty_only_uses_original_exit():
    position = position_for(target_exit=TargetExitProjection(fallback_reason="历史高点不完整"))
    _, revised = plans_for(position)
    assert not exits(revised)
    assert any("历史高点不完整" in reason for item in revised.items for reason in item.reasons)

    for position in (position, position_for()):
        closing, revised = plans_for(position, index=SIGNAL + 60)
        for plan in (closing, revised):
            ((exit_item, order),) = exits(plan)
            assert exit_item.item_id == "position:lot"
            assert exit_item.holding_sessions == 60
            assert order.planned_quantity == 300
            assert order.target_tier is None


def test_fallback_reference_can_schedule_day30_reduction_without_fake_tiers():
    position = position_for(target_exit=TargetExitProjection(
        fallback_reason="历史高点不完整",
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        reduction_remaining=100,
    ))

    _, revised = plans_for(position)

    ((_, order),) = exits(revised)
    assert order.day30_reduction is True
    assert order.target_tier is None
    assert order.target_price is None
    assert order.planned_quantity == 100


def test_fallback_with_no_day30_reduction_does_not_index_missing_tiers():
    position = position_for(
        quantity=100,
        available_quantity=100,
        target_exit=TargetExitProjection(
            fallback_reason="历史高点不完整",
            reference_price=10.0,
            exact_reference_price=Decimal("10.00"),
            reduction_remaining=0,
        ),
    )

    closing, revised = plans_for(position)

    assert closing.status == revised.status == "ready"
    assert not exits(closing)
    assert not exits(revised)
    assert any(item.kind == "position" and item.state == "holding" for item in revised.items)


def test_known_split_on_reduction_day_adjusts_reference_and_keeps_opening_order():
    fallback = TargetExitProjection(
        fallback_reason="历史高点不完整",
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        reduction_remaining=100,
    )
    position = position_for(
        quantity=100,
        available_quantity=100,
        target_exit=fallback,
    )
    market = market_for(SIGNAL + 1)
    session = CALENDAR[SIGNAL + 2]
    action = CorporateAction(
        symbol=SYMBOL,
        ex_date=session,
        available_on=market.as_of.date(),
        share_multiplier=2,
    )
    market = market.model_copy(
        update={"snapshot": market.snapshot.model_copy(update={"actions": (action,)})}
    )
    adjusted = fallback.model_copy(
        update={
            "reference_price": 5.0,
            "exact_reference_price": Decimal("5.00"),
            "reduction_remaining": 200,
        }
    )
    submission_position = position.model_copy(
        update={
            "quantity": 200,
            "available_quantity": 200,
            "target_exit": adjusted,
        }
    )

    _, revised = plans_for(
        position,
        market=market,
        submission_position=submission_position,
    )

    ((item, order),) = exits(revised)
    assert item.item_id == "position-target:reduce:lot"
    assert order.day30_reduction is True
    assert order.target_tier is None
    assert order.target_matching == "open_only"
    assert order.session == session
    assert order.planned_quantity == 200


def _split_reduction_plan(multiplier: str, **target_changes):
    fallback = TargetExitProjection(
        fallback_reason="历史高点不完整",
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        reduction_remaining=200,
    )
    position = position_for(
        quantity=500,
        available_quantity=500,
        target_exit=fallback,
    )
    market = market_for(SIGNAL + 1)
    session = CALENDAR[SIGNAL + 2]
    action = CorporateAction(
        symbol=SYMBOL,
        ex_date=session,
        available_on=market.as_of.date(),
        share_multiplier=float(multiplier),
    )
    market = market.model_copy(
        update={"snapshot": market.snapshot.model_copy(update={"actions": (action,)})}
    )
    exact_reference = Decimal("10") / Decimal(multiplier)
    adjusted_quantity = int(Decimal("500") * Decimal(multiplier))
    adjusted = fallback.model_copy(
        update={
            "reference_price": float(exact_reference),
            "exact_reference_price": exact_reference,
            "reduction_remaining": adjusted_quantity // 500 * 200,
            **target_changes,
        }
    )
    submission_position = position.model_copy(
        update={
            "quantity": adjusted_quantity,
            "available_quantity": adjusted_quantity,
            "target_exit": adjusted,
        }
    )
    _, revised = plans_for(
        position,
        market=market,
        submission_position=submission_position,
    )
    return revised


@pytest.mark.parametrize(
    ("multiplier", "planned_quantity"),
    [("2", 400), ("1.3", 200)],
)
def test_fallback_reduction_uses_exact_reference_across_fractional_split(
    multiplier, planned_quantity
):
    revised = _split_reduction_plan(multiplier)

    ((_, order),) = exits(revised)
    assert order.day30_reduction is True
    assert order.planned_quantity == planned_quantity


@pytest.mark.parametrize(
    "target_changes",
    [
        {"reference_price": 7.69},
        {"exact_reference_price": Decimal("7.702307692307692307692307692")},
        {"reduction_remaining": 300},
    ],
)
def test_fallback_reduction_still_rejects_real_split_mismatch(target_changes):
    revised = _split_reduction_plan("1.3", **target_changes)

    assert not exits(revised)
    assert any(
        "盘前参考价或减仓数量与公司行动不一致" in reason
        for item in revised.items
        for reason in item.reasons
    )


def test_known_cash_dividend_on_reduction_day_keeps_all_frozen_shares():
    fallback = TargetExitProjection(
        fallback_reason="历史高点不完整",
        reference_price=10.0,
        exact_reference_price=Decimal("10.00"),
        reduction_remaining=100,
    )
    position = position_for(
        quantity=100,
        available_quantity=100,
        target_exit=fallback,
    )
    market = market_for(SIGNAL + 1)
    session = CALENDAR[SIGNAL + 2]
    action = CorporateAction(
        symbol=SYMBOL,
        ex_date=session,
        available_on=market.as_of.date(),
        cash_per_share=0.20,
        pay_date=session,
    )
    market = market.model_copy(
        update={"snapshot": market.snapshot.model_copy(update={"actions": (action,)})}
    )
    adjusted = fallback.model_copy(
        update={
            "reference_price": 9.8,
            "exact_reference_price": Decimal("9.80"),
        }
    )
    submission_position = position.model_copy(update={"target_exit": adjusted})

    _, revised = plans_for(
        position,
        market=market,
        submission_position=submission_position,
    )

    ((_, order),) = exits(revised)
    assert order.day30_reduction is True
    assert order.session == session
    assert order.planned_quantity == 100


def test_old_operator_position_still_exits_at_day_sixty_after_version_change(monkeypatch):
    policy = OperatorPolicy.model_validate({
        **FLAG_REBOUND.model_dump(exclude={"strategy_fingerprint"}),
        "strategy_version": "flag-rebound-target-v2",
    })
    active = OperatorReference(
        **policy.model_dump(),
        strategy_fingerprint="sha256:" + sha256(policy.model_dump_json().encode()).hexdigest(),
    )
    monkeypatch.setattr(daily, "resolve_plan_strategy", lambda *args: (active, ()))
    closing, revised = plans_for(
        position_for(), index=SIGNAL + 60, version=active.strategy_version
    )
    for plan in (closing, revised):
        ((exit_item, order),) = exits(plan)
        assert order.planned_quantity == 300
        assert order.target_tier is None
        assert not any(item.order and item.order.side == "buy" for item in plan.items)


def test_operator_exit_is_not_opened_to_a_research_version(monkeypatch):
    policy = OperatorPolicy.model_validate(
        {
            **FLAG_REBOUND.model_dump(exclude={"strategy_fingerprint"}),
            "strategy_version": "flag-rebound-target-v2",
        }
    )
    active = OperatorReference(
        **policy.model_dump(),
        strategy_fingerprint="sha256:" + sha256(policy.model_dump_json().encode()).hexdigest(),
    )
    monkeypatch.setattr(daily, "resolve_plan_strategy", lambda *args: (active, ()))
    closing, revised = plans_for(
        position_for(strategy_version="research-flag-v9", acquired_on=CALENDAR[SIGNAL - 59]),
        index=SIGNAL + 60,
        version=active.strategy_version,
    )
    for plan in (closing, revised):
        assert all(not item.order or item.order.side != "sell" for item in plan.items)


def test_target_is_opt_in_and_prices_cannot_change_after_close():
    position = position_for()
    _, inactive = plans_for(position_for(target_exit=None), version=None)
    assert not exits(inactive)
    assert inactive.target_exit_strategy_version is None

    _, changed = plans_for(
        position,
        submission_position=position_for(
            target_exit=TargetExitProjection(
                lower=TargetExitTier(price=11, remaining_quantity=100),
                upper=TargetExitTier(price=19, remaining_quantity=200),
            )
        ),
    )
    assert not exits(changed)
    assert any("收盘冻结目标不一致" in reason for item in changed.items for reason in item.reasons)

    _, session_changed = plans_for(
        position,
        rules={"effective_date": CALENDAR[SIGNAL + 3], "available_on": CALENDAR[SIGNAL + 1]},
    )
    assert all(order.planned_quantity == 0 for _, order in exits(session_changed))


def test_legacy_positions_orders_and_plans_omit_new_fields():
    position = position_for(target_exit=None)
    v1_closing, v1_revised = plans_for(position, version=None)
    closing, revised = plans_for(position, index=SIGNAL + 60, version=None)
    order = AccountOrder(
        order_id="legacy",
        symbol=SYMBOL,
        strategy_version=position.strategy_version,
        signal_id=position.signal_id,
        signal_date=position.signal_date,
        side="sell",
        valid_on=CALENDAR[SIGNAL + 2],
        quantity=100,
        status="expired",
    )
    assert "target_exit" not in position.model_dump()
    assert "target_tier" not in order.model_dump()
    for plan in (v1_closing, v1_revised):
        assert "target_exit_strategy_version" not in plan.model_dump()
    for plan in (closing, revised):
        order_json = exits(plan)[0][1].model_dump()
        assert not {"target_price", "target_tier"} & order_json.keys()


def test_legacy_target_snapshot_preserves_archived_payload_and_hash():
    account = account_for(positions=(position_for(target_exit=None),))
    payload = account.model_dump(mode="json")
    payload["positions"][0]["target_exit"] = {
        "lower": {"price": 8.0, "remaining_quantity": 100},
        "upper": {"price": 19.0, "remaining_quantity": 200},
        "fallback_reason": None,
        "reference_price": 7.5,
    }
    archived = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    loaded = AccountSnapshot.model_validate_json(archived)

    assert loaded.model_dump_json() == archived
    assert loaded.snapshot_id == "sha256:" + sha256(archived.encode()).hexdigest()


def test_exit_only_pre_open_can_resume_a_mixed_version_close(monkeypatch):
    policy = OperatorPolicy.model_validate(
        {
            **FLAG_REBOUND.model_dump(exclude={"strategy_fingerprint"}),
            "strategy_version": "flag-rebound-target-v2",
        }
    )
    active = OperatorReference(
        **policy.model_dump(),
        strategy_fingerprint="sha256:" + sha256(policy.model_dump_json().encode()).hexdigest(),
    )
    monkeypatch.setattr(daily, "resolve_plan_strategy", lambda *args: (active, ()))
    market = market_for(SIGNAL + 1)
    session = CALENDAR[SIGNAL + 2]
    cutoff = datetime.combine(session, time(9), ZONE)
    old = position_for(
        strategy_version="flag-rebound-close-v1",
        signal_date=CALENDAR[SIGNAL - 10],
        acquired_on=CALENDAR[SIGNAL - 9],
        available_quantity=200,
    )
    account = account_for(
        as_of=market.as_of,
        positions=(old,),
        orders=(
            AccountOrder(
                order_id="old-pending",
                symbol=SYMBOL,
                strategy_version=old.strategy_version,
                signal_id=old.signal_id,
                signal_date=old.signal_date,
                side="sell",
                valid_on=session,
                quantity=100,
                status="pending",
            ),
        ),
        nav=110000,
    )
    request = PlanRequest(study_id=STUDY, signal_date=market.as_of.date(), data_cutoff=market.as_of)
    closing = generate_plan(
        None, request, market=market, account=account,
        target_exit_strategy_version=active.strategy_version,
    )
    assert closing.status == "data_unavailable"
    assert closing.reasons == (
        "账户含其他策略版本的持仓/挂单，未独立验证共享资金联合策略",
    )
    revised = generate_plan(
        None,
        request.model_copy(update={"data_cutoff": cutoff}),
        market=market.model_copy(update={"rules_as_of": cutoff}),
        account=account,
        submission_account=account.model_copy(update={"as_of": cutoff}),
        closing_plan=closing,
        target_exit_strategy_version=active.strategy_version,
    )
    assert revised.status == "data_unavailable"
    assert revised.reasons == closing.reasons
    assert not any(item.order and item.order.side == "buy" for item in revised.items)


def test_exit_planner_fingerprint_is_versioned_and_stable():
    base = "0" * 64
    assert exit_planner_fingerprint(base, "flag-two-tier-exit-v1") != base
    assert exit_planner_fingerprint(base, "flag-two-tier-exit-v1") != exit_planner_fingerprint(
        base, "flag-two-tier-exit-v2"
    )


def test_close_and_pre_open_agree_on_the_implementation_fingerprint():
    closing, revised = plans_for(position_for())
    assert closing.planner_fingerprint == revised.planner_fingerprint


def test_daily_plan_docs_list_the_new_composable_fields():
    docs = (Path(__file__).parents[1] / "docs/daily-plan.md").read_text()
    assert "target_exit" in docs
    assert "position-target:<lower|upper>:<position_id>" in docs
    assert "target_tier" in docs
