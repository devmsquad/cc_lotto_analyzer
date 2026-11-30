"""Filters for POST /api/filter/ - applied to EVERY draw of the analysed game.

Generic names (every game; <tier> is one of the game's tiers, see GET /api/games/):
    filter_<tier>_type   any | exactly | atleast | upto | range      count of winning lines in that tier
    filter_<tier>_value / _min / _max                                integers >= 0
    e.g. power7 filter_3_type … filter_7_type; fun5 filter_straight_type, filter_rumble_type, filter_chance_4_type

Old names that keep working:
    Power 7:  filter_3_type … filter_7_type (= generic), payout_filter_type + payout_value | payout_filter_value,
              payout_filter_min | payout_min, payout_filter_max | payout_max,
              winners_filter_type + winners_value | winners_filter_value, winners_filter_min | winners_min,
              winners_filter_max | winners_max
    Match5_9: straight_5_type/_value, rumble_5_type/_value, chance_5_type … chance_1_type (+ _value),
              total_payout_filter_type/_value/_min/_max, total_winners_filter_type/_value/_min/_max,
              straight_payout_filter_type, rumble_payout_filter_type, chance_payout_filter_type
              (+ straight_payout_value/_min/_max, …) on the payout of that part of the game
Both games:   within_budget_only (payout <= budget), sort_order asc | desc (by total payout; equal payouts in draw order)

A missing value counts as 0 (old behaviour). A filter on a tier the game does not have answers 400.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.games import Game

TYPES = ("any", "exactly", "atleast", "upto", "range")


class FilterError(ValueError):
    def __init__(self, errors: List[Dict[str, str]]):
        super().__init__("Validation failed")
        self.errors = errors


def _int(errors, data, name):
    if data.get(name) in (None, ""):
        return None
    v = data[name]
    ok = (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer()) \
        or (isinstance(v, str) and v.strip().lstrip("-").isdigit())
    if not ok:
        errors.append({"field": name, "message": "A valid integer is required."})
        return None
    v = int(v)
    if v < 0:
        errors.append({"field": name, "message": "Ensure this value is greater than or equal to 0."})
        return None
    return v


def _float(errors, data, name):
    if data.get(name) in (None, ""):
        return None
    v = data[name]
    try:
        if isinstance(v, bool):
            raise ValueError
        v = float(v)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError
    except (TypeError, ValueError):
        errors.append({"field": name, "message": "A valid number is required."})
        return None
    if v < 0:
        errors.append({"field": name, "message": "Ensure this value is greater than or equal to 0."})
        return None
    return v


def _choice(errors, data, name, choices, default="any"):
    v = data.get(name, default)
    if v in (None, ""):
        return default
    if v not in choices:
        errors.append({"field": name, "message": f'"{v}" is not a valid choice.'})
        return default
    return v


def _bool(errors, data, name):
    v = data.get(name, False)
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "on", "false", "0", "no", "off", ""):
        return v.strip().lower() in ("true", "1", "yes", "on")
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    errors.append({"field": name, "message": "Must be a valid boolean."})
    return False


def _first(*values):
    """old `a or b or 0`"""
    for v in values:
        if v:
            return v
    return 0


def _tier_aliases(game: Game) -> Dict[str, str]:
    """old Match5_9 prefixes -> tier"""
    if game.family != "digit":
        return {}
    alias = {f"straight_{game.size}": "straight", f"rumble_{game.size}": "rumble"}
    alias.update({f"chance_{m}": f"chance_{m}" for m in range(game.size, 0, -1)})
    return alias


def validate(game: Game, data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise FilterError([{"field": "non_field_errors", "message": "Invalid data. Expected a dictionary."}])
    errors: List[Dict[str, str]] = []
    f: Dict[str, Any] = {"tiers": {}}

    # tier filters: generic name, or an old alias
    sources: List[Tuple[str, str, bool]] = [(f"filter_{t}", t, True) for t in game.tiers]
    sources += [(prefix, tier, False) for prefix, tier in _tier_aliases(game).items()]
    for prefix, tier, has_range in sources:
        kind = _choice(errors, data, f"{prefix}_type", TYPES if has_range else TYPES[:4])
        if kind == "any":
            continue
        f["tiers"].setdefault(tier, []).append({
            "type": kind, "value": _int(errors, data, f"{prefix}_value") or 0,
            "min": _int(errors, data, f"{prefix}_min") or 0, "max": _int(errors, data, f"{prefix}_max") or 0})
    # a tier filter for a tier this game does not have
    for key in sorted(data):
        m = re.fullmatch(r"filter_(.+)_type", str(key))
        if m and m.group(1) not in game.tiers and data[key] not in (None, "", "any"):
            errors.append({"field": key, "message": f"{game.title} has no tier '{m.group(1)}'. "
                                                    f"Tiers: {', '.join(game.tiers)}"})

    def number_filter(type_names, value_names, min_names, max_names, kind_of=_float):
        kind = "any"
        for n in type_names:
            k = _choice(errors, data, n, TYPES)
            if k != "any":
                kind = k
                break
        return {"type": kind,
                "value": _first(*[kind_of(errors, data, n) for n in value_names]),
                "min": _first(*[kind_of(errors, data, n) for n in min_names]),
                "max": _first(*[kind_of(errors, data, n) for n in max_names])}

    f["payout"] = number_filter(("payout_filter_type", "total_payout_filter_type"),
                                ("payout_value", "payout_filter_value", "total_payout_filter_value"),
                                ("payout_filter_min", "payout_min", "total_payout_filter_min"),
                                ("payout_filter_max", "payout_max", "total_payout_filter_max"))
    f["winners"] = number_filter(("winners_filter_type", "total_winners_filter_type"),
                                 ("winners_value", "winners_filter_value", "total_winners_filter_value"),
                                 ("winners_filter_min", "winners_min", "total_winners_filter_min"),
                                 ("winners_filter_max", "winners_max", "total_winners_filter_max"), _int)
    f["groups"] = {}
    for group in ("straight", "rumble", "chance"):
        g = number_filter((f"{group}_payout_filter_type",), (f"{group}_payout_value",),
                          (f"{group}_payout_min",), (f"{group}_payout_max",))
        if g["type"] != "any":
            if game.family != "digit":
                errors.append({"field": f"{group}_payout_filter_type", "message": f"{game.title} has no {group} part."})
            f["groups"][group] = g
    f["within_budget_only"] = _bool(errors, data, "within_budget_only")
    f["sort_order"] = _choice(errors, data, "sort_order", ("asc", "desc"), "asc")
    if errors:
        raise FilterError(errors)
    return f


def _apply(column: np.ndarray, rule: Dict[str, Any]) -> np.ndarray:
    kind = rule["type"]
    if kind == "exactly":
        return column == rule["value"]
    if kind == "atleast":
        return column >= rule["value"]
    if kind == "upto":
        return column <= rule["value"]
    if kind == "range":
        return (column >= rule["min"]) & (column <= rule["max"])
    return np.ones(len(column), dtype=bool)


def group_payout(game: Game, counts: np.ndarray, payouts: np.ndarray, group: str) -> np.ndarray:
    cols = [i for i, t in enumerate(game.tiers) if t == group or t.startswith(group + "_")]
    return counts[:, cols].astype(np.float64) @ payouts[cols]


def mask_for(game: Game, f: Dict[str, Any], counts: np.ndarray, payout: np.ndarray, winners: np.ndarray,
             budget: float, payouts: Optional[np.ndarray] = None) -> np.ndarray:
    mask = np.ones(len(payout), dtype=bool)
    for tier, rules in f["tiers"].items():
        col = counts[:, game.tiers.index(tier)]
        for rule in rules:
            mask &= _apply(col, rule)
    if f["payout"]["type"] != "any":
        mask &= _apply(payout, f["payout"])
    if f["winners"]["type"] != "any":
        mask &= _apply(winners, f["winners"])
    for group, rule in f["groups"].items():
        mask &= _apply(group_payout(game, counts, payouts, group), rule)
    if f["within_budget_only"]:
        mask &= payout <= budget
    return mask


def order_of(indexes: np.ndarray, payout: np.ndarray, sort_order: str) -> np.ndarray:
    indexes = np.asarray(indexes)
    p = np.asarray(payout)[indexes]
    return indexes[np.argsort(-p if sort_order == "desc" else p, kind="stable")]


def describe(f: Dict[str, Any]) -> List[Tuple[str, str]]:
    out = [(t, r["type"]) for t, rules in f["tiers"].items() for r in rules]
    for name in ("payout", "winners"):
        if f[name]["type"] != "any":
            out.append((name, f[name]["type"]))
    out += [(f"{g}_payout", r["type"]) for g, r in f["groups"].items()]
    if f["within_budget_only"]:
        out.append(("within_budget_only", "true"))
    return out
