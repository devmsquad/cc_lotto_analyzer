"""The draw games the analyzer knows. Rules and default payouts are the ones of cc_lotto
(games_ops/games/definitions) and of the old Power 7 analyzer.

digit games (fun5, lucky3, 4ball): the draw is N digits 0-9 (order matters, digits may repeat).
    straight  = all N digits in the same order
    rumble    = the same N digits in any order
    chance_m  = the LAST m digits equal (only the highest m counts), m = N .. 1
pool games (xtreme6, power7): the draw is K different numbers from 1..P, order does not matter.
    tier "m"  = the ticket has exactly m of the draw's numbers, m = K .. min_match

A winning line gets the tier's payout (fixed per line; the stake does not multiply it), as in both old
analyzers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class Game:
    name: str
    title: str
    family: str                        # "digit" | "pool"
    size: int                          # digits per line / numbers per line
    pool_max: int = 9                  # pool games: numbers 1..pool_max
    min_match: int = 1                 # pool games: lowest winning match
    default_payouts: Dict[str, float] = field(default_factory=dict)
    products: Tuple[str, ...] = ()     # product names in order exports (normalized)
    legacy_payout_fields: Dict[str, str] = field(default_factory=dict)   # old form field -> tier

    @property
    def tiers(self) -> Tuple[str, ...]:
        if self.family == "digit":
            return ("straight", "rumble") + tuple(f"chance_{m}" for m in range(self.size, 0, -1))
        return tuple(str(m) for m in range(self.size, self.min_match - 1, -1))

    def tier_label(self, tier: str) -> str:
        if tier == "straight":
            return f"{self.size} Match"
        if tier == "rumble":
            return f"{self.size} Match Rumble"
        if tier.startswith("chance_"):
            return f"{tier.split('_')[1]} Match"
        return f"{tier} Match Prize"


def _digit_legacy(size: int) -> Dict[str, str]:
    """cc_lotto payout fields: chance_5 = all digits, chance_4 = one less, ... (slot names), plus the
    Match5_9 names (straight_5_payout, chance_m_payout = m digits)."""
    legacy = {"straight_5_payout": "straight", "rumble_5_payout": "rumble",
              "straight_payout": "straight", "rumble_payout": "rumble"}
    for slot in range(5, 0, -1):          # slot chance_5 -> size, chance_4 -> size-1, ...
        m = size - (5 - slot)
        if m >= 1:
            legacy[f"chance_{slot}_payout"] = f"chance_{m}"
            legacy[f"match_{slot + 1}_payout"] = f"chance_{m}"   # cc_lotto alias: match_6 -> slot chance_5, …
    return legacy


def _pool_legacy(size: int, min_match: int) -> Dict[str, str]:
    legacy = {f"payout_{m}": str(m) for m in range(min_match, size + 1)}            # Power 7 form
    legacy.update({f"match_{m}_payout": str(m) for m in range(min_match, size + 1)})  # cc_lotto aliases
    for slot in range(5, 0, -1):                                                     # cc_lotto slots
        m = size - (5 - slot)
        if m >= min_match:
            legacy[f"chance_{slot}_payout"] = str(m)
    return legacy


GAMES: Dict[str, Game] = {
    g.name: g for g in (
        Game("fun5", "FUN 5", "digit", 5,
             default_payouts={"straight": 40000, "rumble": 1000, "chance_5": 8000, "chance_4": 5000,
                              "chance_3": 1250, "chance_2": 85, "chance_1": 10},
             products=("FUN 5", "FUN5", "MATCH5 9", "MATCH 5 9"), legacy_payout_fields=_digit_legacy(5)),
        Game("lucky3", "LUCKY 3", "digit", 3,
             default_payouts={"straight": 3000, "rumble": 500, "chance_3": 1200, "chance_2": 100, "chance_1": 10},
             products=("LUCKY 3", "LUCKY3"), legacy_payout_fields=_digit_legacy(3)),
        Game("4ball", "4 BALL", "digit", 4,
             default_payouts={"straight": 30000, "rumble": 750, "chance_4": 7000, "chance_3": 1150,
                              "chance_2": 75, "chance_1": 10},
             products=("4 BALL", "4BALL", "FOUR BALL", "FOURBALL"), legacy_payout_fields=_digit_legacy(4)),
        Game("xtreme6", "XTREME 6", "pool", 6, pool_max=25, min_match=3,
             default_payouts={"6": 35000, "5": 2500, "4": 80, "3": 10},
             products=("XTREME 6", "XTREME6", "EXTREME 6", "EXTREME6"), legacy_payout_fields=_pool_legacy(6, 3)),
        Game("power7", "POWER 7", "pool", 7, pool_max=40, min_match=3,
             default_payouts={"7": 300000, "6": 200000, "5": 10000, "4": 200, "3": 20},
             products=("POWER 7", "POWER7"), legacy_payout_fields=_pool_legacy(7, 3)),
    )
}
ALIASES = {"fun 5": "fun5", "match5_9": "fun5", "match59": "fun5", "lucky 3": "lucky3", "4 ball": "4ball",
           "fourball": "4ball", "xtreme 6": "xtreme6", "extreme6": "xtreme6", "power 7": "power7"}


def norm_product(value) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(value if value is not None else "").upper()).strip()


_PRODUCT_TO_GAME = {norm_product(p): g.name for g in GAMES.values() for p in g.products}


def game_for_product(value) -> Optional[str]:
    return _PRODUCT_TO_GAME.get(norm_product(value))


def get_game(name: str) -> Game:
    key = str(name or "").strip().lower()
    key = ALIASES.get(key, key).replace(" ", "")
    if key not in GAMES:
        raise KeyError(f"Unknown game '{name}'. Use one of: {', '.join(GAMES)}")
    return GAMES[key]
