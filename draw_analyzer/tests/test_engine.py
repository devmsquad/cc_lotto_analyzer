"""Counting engines vs the rules written out one line at a time (every game)."""
import random

import numpy as np
import pytest

from app.engine import CHANCE, RUMBLE, STRAIGHT, engine_for, payout_vector
from app.games import GAMES, get_game
from tests.helpers import random_line, reference_counts

SIZES = {"lucky3": 1000, "4ball": 10_000, "fun5": 100_000, "xtreme6": 177_100, "power7": 18_643_560}


@pytest.mark.parametrize("name", list(GAMES))
def test_total_draws_and_index_round_trip(name):
    e = engine_for(name)
    assert e.total_draws == SIZES[name]
    rng = np.random.default_rng(1)
    idx = np.r_[0, 1, e.total_draws - 1, rng.integers(0, e.total_draws, 500)]
    nums = e.draw_numbers(idx)
    assert [e.draw_index(n.tolist()) for n in nums] == idx.tolist()
    assert e.parse_draw(",".join(map(str, nums[5]))) == nums[5].tolist()
    if GAMES[name].family == "pool":
        assert nums[0].tolist() == list(range(1, GAMES[name].size + 1))           # first draw 1,2,3,...
        assert all(sorted(set(n)) == n.tolist() for n in nums)


@pytest.mark.parametrize("name", list(GAMES))
def test_parse_draw_rejects_bad(name):
    e, g = engine_for(name), get_game(name)
    bad = ["", "a,b", ",".join(["1"] * (g.size + 1))]
    if g.family == "pool":
        bad += [",".join(map(str, [1] * g.size)), ",".join(map(str, list(range(1, g.size)) + [g.pool_max + 1]))]
    else:
        bad += [",".join(["10"] * g.size)]
    for text in bad:
        with pytest.raises(ValueError):
            e.parse_draw(text)


@pytest.mark.parametrize("name", list(GAMES))
def test_counts_match_rules(name):
    g, e, r = get_game(name), engine_for(name), random.Random(7)
    n = 60 if name == "power7" else 300
    lines = [random_line(g, r) for _ in range(n)]
    lines += [lines[0]] * 3                                      # same line several times
    flags = [r.choice([STRAIGHT, RUMBLE, CHANCE, STRAIGHT | CHANCE, 7]) if g.family == "digit" else CHANCE
             for _ in lines]
    numbers0 = np.array([l if g.family == "digit" else sorted(x - 1 for x in l) for l in lines], dtype=np.uint8)
    counts = e.count_all(numbers0, np.array(flags, dtype=np.uint8), workers=2)
    assert counts.shape == (e.total_draws, len(g.tiers))
    draws = [lines[0], lines[1]] + [random_line(g, r) for _ in range(120 if name != "power7" else 40)]
    for d in draws:
        d = d if g.family == "digit" else sorted(d)
        idx = e.draw_index(d)
        assert counts[idx].tolist() == reference_counts(g, lines, flags, d).tolist(), (name, d)
    if g.family == "pool":                                        # exact identity over all draws
        from math import comb
        for j, t in enumerate(g.tiers):
            k = int(t)
            assert counts[:, j].sum() == len(lines) * comb(g.size, k) * comb(g.pool_max - g.size, g.size - k)
    else:
        assert counts[:, g.tiers.index("straight")].sum() == sum(1 for f in flags if f & STRAIGHT)


def test_payout_vector_order():
    g = get_game("fun5")
    v = payout_vector(g, g.default_payouts)
    assert v.tolist() == [g.default_payouts[t] for t in g.tiers]


def test_empty_lines():
    for name in GAMES:
        g, e = get_game(name), engine_for(name)
        if name == "power7":
            continue
        c = e.count_all(np.zeros((0, g.size), dtype=np.uint8), np.zeros(0, dtype=np.uint8), workers=1)
        assert c.shape == (e.total_draws, len(g.tiers)) and not c.any()
