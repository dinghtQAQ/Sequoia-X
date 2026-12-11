"""FLAG 默认卖出选用版本的身份、按日选择和旧 JSON 兼容。"""

import json
from datetime import date

import pytest
from pydantic import ValidationError

from sequoia_x.planning.operator_selection import (
    FLAG_OPERATOR_CANDIDATES,
    FLAG_OPERATOR_REFERENCES,
    FLAG_REBOUND,
    FLAG_REBOUND_CANDIDATE_SELECTION_DATE,
    FLAG_REBOUND_CANDIDATE_VERSION,
    FLAG_REBOUND_CLOSE_CANDIDATE,
    FLAG_REBOUND_CLOSE_V1,
    FLAG_REBOUND_CLOSE_V2,
    FLAG_REBOUND_ENTRY_OBSERVATION_START,
    FLAG_REBOUND_RESISTANCE,
    FLAG_REBOUND_SELL_SELECTION_DATE,
    FLAG_REBOUND_SOURCE_ISSUE_18,
    FLAG_REBOUND_SOURCE_ISSUE_19,
    OperatorPolicy,
    OperatorReference,
    ResistanceSellRule,
    operator_migration,
    operator_reference_for_version,
    resolve_operator_reference,
    select_operator_reference,
)

OLD_REFERENCE_FINGERPRINT = (
    "sha256:50d86331cb49122171b870088f9e48e11f06fed421028d16d3f3fb62100109ae"
)
OLD_REFERENCE_JSON = (
    '{"study_id":"flag-rebound","evidence_kind":"operator_selected","source_issue":"https://git'
    'hub.com/dinghtQAQ/Sequoia-X/issues/18","effective_from":"2026-12-01","strategy_version":"f'
    'lag-rebound-close-v1","family":"flag","universe_id":"frozen-cache-SSE_MAIN:c653f220de5b8f8'
    '008a40dc65bd5be84cb9f8b8e03ec014d26f33eafe2baec5b","trading":{"initial_capital":100000.0,"'
    'max_position_fraction":0.2,"max_positions":5,"entry_order_time":"next_session_open_limit e'
    'ntry_rule:4b022c6aed5431ebac5b5988bbc3a2cfc13d3d0ee6c26bee81e7bb9f30686572","fees":["execu'
    'tion_policy:4abe5a709b2c8914b83d65b1f7e63775f0f0c46c5ea9479d0edecc608de194a2"],"slippage":'
    '"execution_policy:4abe5a709b2c8914b83d65b1f7e63775f0f0c46c5ea9479d0edecc608de194a2","capac'
    'ity":"selection_policy:7b7c477f55ce1d5e8395273a819bde707882cb9248e135fd59f347ce7db6f079","'
    'repeat_signal_policy":"ignore_while_open","holding_sessions":60,"holding_count":"actual_en'
    'try_session_is_day_1","exit_order_time":"after_day_60_close_next_tradable_open","trade_att'
    'ribution":"signal_lot_aggregate_partial_fills_until_flat"},"execution":{"algorithm_version'
    '":"daily-open-limit-v1","order_type":"limit_at_verified_session_bounds","fees":[{"effectiv'
    'e_from":"2024-01-01","commission_rate":0.0003,"min_commission":5.0,"stamp_tax_rate":0.0005'
    ',"transfer_fee_rate":0.00001}],"max_order_quantity":1000000,"slippage_bps":10.0,"max_volum'
    'e_participation":0.01,"volume_model":"daily_volume_upper_bound","entry_tif":"next_session_'
    'day","sale_proceeds":"available_after_opening_auction","dividend_proceeds":"available_at_s'
    'ession_end"},"selection":{"daily_entry_slots":5,"selection":"symbol_order","seed":20261114'
    '},"entry_rule":{"kind":"rebound_close","wait_sessions":3,"pullback_bps":null,"rebound_bps"'
    ':200},"strategy_fingerprint":"sha256:50d86331cb49122171b870088f9e48e11f06fed421028d16d3f3f'
    'b62100109ae"}'
)


def test_real_old_reference_json_reloads_with_original_identity():
    loaded = OperatorReference.model_validate_json(OLD_REFERENCE_JSON)

    assert loaded == FLAG_REBOUND == FLAG_REBOUND_CLOSE_V1
    assert loaded.strategy_fingerprint == OLD_REFERENCE_FINGERPRINT
    assert loaded.strategy_version == "flag-rebound-close-v1"
    assert loaded.effective_from == FLAG_REBOUND_ENTRY_OBSERVATION_START
    assert loaded.source_issue == FLAG_REBOUND_SOURCE_ISSUE_18
    assert loaded.sell_rule is None
    assert "sell_rule" not in json.loads(OLD_REFERENCE_JSON)
    assert loaded.model_dump_json() == OLD_REFERENCE_JSON
    assert FLAG_REBOUND.model_dump_json() == OLD_REFERENCE_JSON

    payload = json.loads(OLD_REFERENCE_JSON)
    payload.pop("strategy_fingerprint")
    policy = OperatorPolicy.model_validate(payload)
    assert policy.model_dump() == FLAG_REBOUND.model_dump(exclude={"strategy_fingerprint"})


def test_new_version_binds_the_same_entry_to_resistance_60_75_95():
    assert FLAG_REBOUND_CLOSE_V2.strategy_version == "flag-rebound-close-v2"
    assert FLAG_REBOUND_CLOSE_V2.effective_from == FLAG_REBOUND_SELL_SELECTION_DATE
    assert FLAG_REBOUND_CLOSE_V2.source_issue == FLAG_REBOUND_SOURCE_ISSUE_19
    assert FLAG_REBOUND_CLOSE_V2.entry_rule == FLAG_REBOUND_CLOSE_V1.entry_rule
    assert FLAG_REBOUND_CLOSE_V2.trading == FLAG_REBOUND_CLOSE_V1.trading
    assert FLAG_REBOUND_CLOSE_V2.execution == FLAG_REBOUND_CLOSE_V1.execution
    assert FLAG_REBOUND_CLOSE_V2.selection == FLAG_REBOUND_CLOSE_V1.selection
    assert FLAG_REBOUND_CLOSE_V2.universe_id == FLAG_REBOUND_CLOSE_V1.universe_id
    assert (
        FLAG_REBOUND_CLOSE_V2.strategy_fingerprint
        != FLAG_REBOUND_CLOSE_V1.strategy_fingerprint
    )

    rule = FLAG_REBOUND_CLOSE_V2.sell_rule
    assert isinstance(rule, ResistanceSellRule)
    assert rule.rule_id == "resistance_60_75_95"
    assert rule.version == "resistance-60-75-95-v1"
    assert rule.kind == "resistance_quantile"
    assert rule.lookback_sessions == 60
    assert rule.lower_quantile == 0.75
    assert rule.upper_quantile == 0.95
    assert rule.lower_floor == 1.03
    assert rule.upper_floor == 1.06
    assert rule.rounding == "ceil_to_cent"
    assert rule.quote_tick == 0.01
    assert rule.tiers == 2
    assert rule.lower_tier_fraction == 0.5
    assert rule.lower_tier_lot_rounding == "down_to_board_lot"
    assert rule.first_sell_session == "next_market_session"
    assert rule.order_time == "opening_auction_limit"
    assert rule.t_plus_one is True
    assert rule.backstop_sessions == 60
    assert rule.backstop_order_time == "after_day_60_close_next_tradable_open"
    assert rule.fallback == "original_60_session_exit"


def test_new_reference_fingerprint_round_trips_and_rejects_tampering():
    payload = FLAG_REBOUND_CLOSE_V2.model_dump_json()
    assert "sell_rule" in json.loads(payload)
    loaded = OperatorReference.model_validate_json(payload)
    assert loaded == FLAG_REBOUND_CLOSE_V2
    assert loaded.strategy_fingerprint == FLAG_REBOUND_CLOSE_V2.strategy_fingerprint

    tampered = json.loads(payload)
    tampered["strategy_version"] = "flag-rebound-close-v3"
    with pytest.raises(ValidationError, match="指纹"):
        OperatorReference.model_validate(tampered)


def test_selection_uses_the_decision_close_not_the_observation_start():
    assert FLAG_REBOUND_ENTRY_OBSERVATION_START == date(2026, 12, 1)
    assert FLAG_REBOUND_SELL_SELECTION_DATE == date(2026, 12, 7)
    assert select_operator_reference(date(2026, 11, 30)) is None
    assert select_operator_reference(date(2026, 12, 1)) == FLAG_REBOUND_CLOSE_V1
    assert select_operator_reference(date(2026, 12, 4)) == FLAG_REBOUND_CLOSE_V1
    assert select_operator_reference(date(2026, 12, 6)) == FLAG_REBOUND_CLOSE_V1
    assert select_operator_reference(date(2026, 12, 7)) == FLAG_REBOUND_CLOSE_V2
    assert select_operator_reference(date(2026, 12, 8)) == FLAG_REBOUND_CLOSE_V2
    assert FLAG_OPERATOR_REFERENCES == (FLAG_REBOUND_CLOSE_V1, FLAG_REBOUND_CLOSE_V2)
    assert FLAG_REBOUND_RESISTANCE == FLAG_REBOUND_CLOSE_V2


def test_frozen_plan_reference_wins_over_later_selection():
    loaded_old = OperatorReference.model_validate_json(OLD_REFERENCE_JSON)
    assert resolve_operator_reference(loaded_old, date(2026, 12, 8)) == loaded_old
    assert (
        resolve_operator_reference(FLAG_REBOUND_CLOSE_V1, date(2026, 12, 7))
        == FLAG_REBOUND_CLOSE_V1
    )
    assert (
        resolve_operator_reference(FLAG_REBOUND_CLOSE_V1, date(2026, 12, 8))
        == FLAG_REBOUND_CLOSE_V1
    )
    assert (
        resolve_operator_reference(FLAG_REBOUND_CLOSE_V2, date(2026, 12, 8))
        == FLAG_REBOUND_CLOSE_V2
    )
    assert resolve_operator_reference(None, date(2026, 12, 6)) == FLAG_REBOUND_CLOSE_V1
    assert resolve_operator_reference(None, date(2026, 12, 7)) == FLAG_REBOUND_CLOSE_V2
    assert resolve_operator_reference(None, date(2026, 11, 30)) is None


def test_migration_only_identifies_the_known_old_reference():
    migration = operator_migration(FLAG_REBOUND_CLOSE_V1)
    assert migration is not None
    assert migration.from_reference == FLAG_REBOUND_CLOSE_V1
    assert migration.to_reference == FLAG_REBOUND_CLOSE_V2
    assert migration.effective_from == FLAG_REBOUND_SELL_SELECTION_DATE
    assert migration.applies_to == "new_buys_only"
    assert operator_migration(FLAG_REBOUND_CLOSE_V2) is None

    loaded_old = OperatorReference.model_validate_json(OLD_REFERENCE_JSON)
    assert operator_migration(loaded_old) == migration


def test_explicit_candidate_combines_all_review_components_without_auto_activation():
    candidate = FLAG_REBOUND_CLOSE_CANDIDATE

    assert candidate.strategy_version == FLAG_REBOUND_CANDIDATE_VERSION
    assert candidate.effective_from == FLAG_REBOUND_CANDIDATE_SELECTION_DATE
    assert candidate.target_matching == "day_strict"
    assert candidate.day30_reduce is True
    assert candidate.opening_fill_basis == "open_known"
    assert candidate.entry_rule.require_up_close is True
    assert candidate.selection.selection == "flag_consolidation_10d_asc"
    assert candidate.sell_rule == FLAG_REBOUND_CLOSE_V2.sell_rule
    assert candidate.strategy_fingerprint not in {
        FLAG_REBOUND_CLOSE_V1.strategy_fingerprint,
        FLAG_REBOUND_CLOSE_V2.strategy_fingerprint,
    }
    assert FLAG_OPERATOR_CANDIDATES == (candidate,)
    assert candidate not in FLAG_OPERATOR_REFERENCES

    assert select_operator_reference(FLAG_REBOUND_CANDIDATE_SELECTION_DATE) == (
        FLAG_REBOUND_CLOSE_V2
    )
    assert select_operator_reference(
        FLAG_REBOUND_CANDIDATE_SELECTION_DATE,
        FLAG_REBOUND_CANDIDATE_VERSION,
    ) == candidate
    assert select_operator_reference(
        FLAG_REBOUND_CANDIDATE_SELECTION_DATE.replace(day=10),
        FLAG_REBOUND_CANDIDATE_VERSION,
    ) is None
    assert operator_reference_for_version(FLAG_REBOUND_CANDIDATE_VERSION) == candidate
    with pytest.raises(ValueError, match="未知"):
        operator_reference_for_version("flag-rebound-close-v99")


@pytest.mark.parametrize(
    "changes",
    [
        {"lookback_sessions": 59},
        {"lower_quantile": 0.7},
        {"upper_quantile": 0.9},
        {"lower_floor": 1.02},
        {"upper_floor": 1.05},
        {"t_plus_one": False},
        {"backstop_sessions": 59},
    ],
)
def test_resistance_rule_rejects_parameters_outside_the_selected_version(changes):
    with pytest.raises(ValidationError):
        ResistanceSellRule(**changes)
