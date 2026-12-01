"""Filter validation (generic + old Power 7 / Match5_9 names) and masks."""
import numpy as np
import pytest

from app import filters
from app.engine import payout_vector
from app.games import get_game

P7, F5 = get_game("power7"), get_game("fun5")


def v(game, data):
    return filters.validate(game, data)


def test_generic_and_power7_names():
    f = v(P7, {"filter_3_type": "atleast", "filter_3_value": "2", "filter_7_type": "exactly", "filter_7_value": 0,
               "payout_filter_type": "range", "payout_min": 10, "payout_max": "100.5",
               "winners_filter_type": "upto", "winners_value": 9, "sort_order": "desc", "within_budget_only": "true"})
    assert f["tiers"] == {"3": [{"type": "atleast", "value": 2, "min": 0, "max": 0}],
                          "7": [{"type": "exactly", "value": 0, "min": 0, "max": 0}]}
    assert f["payout"] == {"type": "range", "value": 0, "min": 10.0, "max": 100.5}
    assert f["winners"]["type"] == "upto" and f["winners"]["value"] == 9
    assert f["sort_order"] == "desc" and f["within_budget_only"] is True


def test_match5_9_names():
    f = v(F5, {"straight_5_type": "exactly", "straight_5_value": 0, "chance_3_type": "atleast", "chance_3_value": 4,
               "filter_rumble_type": "range", "filter_rumble_min": 1, "filter_rumble_max": 3,
               "total_payout_filter_type": "upto", "total_payout_filter_value": 5000,
               "total_winners_filter_type": "atleast", "total_winners_filter_value": 1,
               "chance_payout_filter_type": "upto", "chance_payout_value": 300})
    assert set(f["tiers"]) == {"straight", "chance_3", "rumble"}
    assert f["payout"]["type"] == "upto" and f["payout"]["value"] == 5000
    assert f["winners"]["value"] == 1 and f["groups"]["chance"]["value"] == 300


@pytest.mark.parametrize("game,data,field", [
    (P7, {"filter_straight_type": "exactly"}, "filter_straight_type"),       # tier of another game
    (F5, {"filter_7_type": "exactly"}, "filter_7_type"),
    (P7, {"straight_payout_filter_type": "upto"}, "straight_payout_filter_type"),
    (P7, {"filter_3_type": "between"}, "filter_3_type"),
    (P7, {"filter_3_type": "exactly", "filter_3_value": "x"}, "filter_3_value"),
    (P7, {"filter_3_type": "exactly", "filter_3_value": -1}, "filter_3_value"),
    (P7, {"payout_filter_type": "exactly", "payout_value": "nan"}, "payout_value"),
    (P7, {"within_budget_only": "maybe"}, "within_budget_only"),
    (P7, {"sort_order": "up"}, "sort_order"),
    (F5, {"chance_3_type": "range"}, "chance_3_type"),                       # old names had no range
])
def test_errors(game, data, field):
    with pytest.raises(filters.FilterError) as exc:
        v(game, data)
    assert field in [e["field"] for e in exc.value.errors]


def test_not_a_dict():
    with pytest.raises(filters.FilterError):
        v(P7, [1, 2])


def test_mask_and_order():
    g = F5
    counts = np.array([[1, 0, 0, 0, 0, 0, 2], [0, 1, 0, 0, 1, 0, 0], [0, 0, 0, 0, 0, 0, 0], [0, 0, 1, 0, 0, 0, 0]])
    pv = payout_vector(g, g.default_payouts)
    payout = counts @ pv
    winners = counts.sum(1)
    f = v(g, {"total_winners_filter_type": "atleast", "total_winners_filter_value": 1})
    m = filters.mask_for(g, f, counts, payout, winners, 1e9, pv)
    assert m.tolist() == [True, True, False, True]
    f = v(g, {"rumble_payout_filter_type": "atleast", "rumble_payout_value": 1})
    assert filters.mask_for(g, f, counts, payout, winners, 1e9, pv).tolist() == [False, True, False, False]
    f = v(g, {"chance_payout_filter_type": "exactly", "chance_payout_value": 1250 + 0})
    # chance part of draw 1 = one chance_3 (1250)
    assert filters.mask_for(g, f, counts, payout, winners, 1e9, pv).tolist() == [False, True, False, False]
    f = v(g, {"within_budget_only": True})
    assert filters.mask_for(g, f, counts, payout, winners, 8000, pv).tolist() == [False, True, True, True]   # 40020 > 8000; 2250; 0; 8000
    order = filters.order_of(np.arange(4), np.array([5.0, 1.0, 5.0, 0.0]), "desc")
    assert order.tolist() == [0, 2, 1, 3]                        # equal payouts keep draw order
