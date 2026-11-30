"""Match engines: for EVERY possible draw of a game, how many lines win each tier.

Lines (the input, from a file or the database):
    numbers0  (n, size) uint8   digit games: the digits 0-9 in order; pool games: sorted, 0-based
    flags     (n,) uint8        bit 1 straight, bit 2 rumble, bit 4 chance (pool games: always 4)

Digit games (10**N draws, index = the draw read as a number, "0,4,2" = 42):
    straight[v] = lines with value v; rumble[v] = lines with the same sorted digits;
    chance: lines whose last m digits equal, minus those whose last m+1 digits equal.
Pool games (C(P,K) draws, index = lexicographic position, as itertools.combinations):
    for k = min..K count the lines containing each k-number set; for a draw D,
    N_k(D) = sum over D's k-subsets = sum over lines of C(|line ∩ D|, k); exact x_j from N_k top down.
Both are exact integer counts; tests/ check them against brute force (every draw where provable).
"""

from __future__ import annotations

import itertools
import os
from concurrent.futures import ProcessPoolExecutor
from math import comb
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np

from app.games import Game

STRAIGHT, RUMBLE, CHANCE = 1, 2, 4


class Engine:
    game: Game

    def __init__(self, game: Game):
        self.game = game

    # interface ------------------------------------------------------------
    total_draws: int

    def count_all(self, numbers0: np.ndarray, flags: np.ndarray, *, workers: int = 0,
                  progress: Optional[Callable[[int, int], None]] = None) -> np.ndarray:
        raise NotImplementedError

    def draw_numbers(self, indexes: Sequence[int]) -> np.ndarray:
        """index -> (n, size) numbers as shown to people (digits 0-9 / numbers 1..P)."""
        raise NotImplementedError

    def draw_index(self, numbers: Sequence[int]) -> int:
        raise NotImplementedError

    def line_results(self, numbers0: np.ndarray, flags: np.ndarray, draw: Sequence[int]) -> np.ndarray:
        """(n, len(tiers)) bool: which tier each line wins for this draw (brute force, per line)."""
        raise NotImplementedError

    def parse_draw(self, text: str) -> List[int]:
        raise NotImplementedError


# =========================================================================== digit games

class DigitEngine(Engine):
    def __init__(self, game: Game):
        super().__init__(game)
        self.n = game.size
        self.total_draws = 10 ** self.n
        self._weights = 10 ** np.arange(self.n - 1, -1, -1, dtype=np.int64)

    def values(self, digits: np.ndarray) -> np.ndarray:
        return digits.astype(np.int64) @ self._weights

    def sorted_values(self, digits: np.ndarray) -> np.ndarray:
        return np.sort(digits.astype(np.int64), axis=1) @ self._weights

    def all_digits(self) -> np.ndarray:
        v = np.arange(self.total_draws, dtype=np.int64)
        return ((v[:, None] // self._weights[None, :]) % 10).astype(np.uint8)

    def count_all(self, numbers0, flags, *, workers=0, progress=None):
        n, size = self.n, self.total_draws
        vals = self.values(numbers0) if len(numbers0) else np.zeros(0, dtype=np.int64)
        draws = np.arange(size, dtype=np.int64)
        out = np.zeros((size, len(self.game.tiers)), dtype=np.int64)
        s = (flags & STRAIGHT) > 0
        out[:, 0] = np.bincount(vals[s], minlength=size)
        r = (flags & RUMBLE) > 0
        sorted_hist = np.bincount(self.sorted_values(numbers0[r]) if r.any() else np.zeros(0, dtype=np.int64),
                                  minlength=size)
        out[:, 1] = sorted_hist[self.sorted_values(self.all_digits())]
        c = (flags & CHANCE) > 0
        cv = vals[c]
        at_least = {m: np.bincount(cv % 10 ** m, minlength=10 ** m)[draws % 10 ** m] for m in range(1, n + 1)}
        for col, m in enumerate(range(n, 0, -1), start=2):
            out[:, col] = at_least[m] - (at_least[m + 1] if m < n else 0)
        if progress:
            progress(size, size)
        return out.astype(np.int32)

    def draw_numbers(self, indexes):
        idx = np.asarray(indexes, dtype=np.int64)
        if len(idx) and (idx.min() < 0 or idx.max() >= self.total_draws):
            raise ValueError("draw index out of range")
        return (idx[:, None] // self._weights[None, :]) % 10

    def draw_index(self, numbers):
        return int(np.asarray(numbers, dtype=np.int64) @ self._weights)

    def parse_draw(self, text):
        parts = [p.strip() for p in str(text).split(",")] if "," in str(text) else list(str(text).strip())
        if len(parts) != self.n or not all(p.isdigit() and len(p) == 1 for p in parts):
            raise ValueError(f"{self.game.title}: the combination must be {self.n} digits 0-9, e.g. "
                             + ",".join(str(i) for i in range(1, self.n + 1)))
        return [int(p) for p in parts]

    def line_results(self, numbers0, flags, draw):
        n = self.n
        d = np.asarray(draw, dtype=np.int64)
        lines = numbers0.astype(np.int64)
        res = np.zeros((len(lines), len(self.game.tiers)), dtype=bool)
        eq = lines == d[None, :]
        res[:, 0] = ((flags & STRAIGHT) > 0) & eq.all(axis=1)
        res[:, 1] = ((flags & RUMBLE) > 0) & (np.sort(lines, axis=1) == np.sort(d)[None, :]).all(axis=1)
        chance = (flags & CHANCE) > 0
        best = np.zeros(len(lines), dtype=np.int64)
        for m in range(1, n + 1):  # highest m whose last m digits are equal
            best = np.where(eq[:, n - m:].all(axis=1), m, best)
        for col, m in enumerate(range(n, 0, -1), start=2):
            res[:, col] = chance & (best == m)
        return res


# =========================================================================== pool games

_WORKER: Dict[str, object] = {}


class PoolEngine(Engine):
    BLOCK = 400_000

    def __init__(self, game: Game):
        super().__init__(game)
        self.k, self.p, self.min = game.size, game.pool_max, game.min_match
        self.levels = tuple(range(self.min, self.k + 1))
        self.total_draws = comb(self.p, self.k)
        self._binom = np.array([[comb(n, i) for i in range(self.k + 1)] for n in range(self.p)], dtype=np.int64)
        if self._binom.max() >= 2 ** 31:
            raise ValueError("pool too large")
        self._binom32 = self._binom.astype(np.int32)
        self._subsets = {k: np.array(list(itertools.combinations(range(self.k), k)), dtype=np.intp) for k in self.levels}
        self._all: Optional[np.ndarray] = None

    # counting --------------------------------------------------------------
    def _ranks(self, rows0: np.ndarray, k: int) -> np.ndarray:
        values = self._binom32[rows0.astype(np.intp)]
        subsets = self._subsets[k]
        ranks = values[:, subsets[:, 0], 1].copy()
        for i in range(1, k):
            ranks += values[:, subsets[:, i], i + 1]
        return ranks

    def build_tables(self, lines0: np.ndarray) -> Dict[int, np.ndarray]:
        tables = {}
        for k in self.levels:
            if len(lines0):
                tables[k] = np.bincount(self._ranks(lines0, k).ravel(), minlength=comb(self.p, k)).astype(np.int32)
            else:
                tables[k] = np.zeros(comb(self.p, k), dtype=np.int32)
        return tables

    def match_counts(self, draws0: np.ndarray, tables: Dict[int, np.ndarray]) -> np.ndarray:
        """(n, len(tiers)) int64, tiers in order K..min."""
        n_k = {k: tables[k][self._ranks(draws0, k)].sum(axis=1, dtype=np.int64) for k in self.levels}
        exact: Dict[int, np.ndarray] = {}
        for j in range(self.k, self.min - 1, -1):
            x = n_k[j].copy()
            for m in range(j + 1, self.k + 1):
                x -= comb(m, j) * exact[m]
            exact[j] = x
        return np.stack([exact[j] for j in range(self.k, self.min - 1, -1)], axis=1)

    def all_draws0(self) -> np.ndarray:
        if self._all is None:
            level = {s: np.arange(s, self.p, dtype=np.uint8).reshape(-1, 1) for s in range(self.p)}
            for j in range(2, self.k + 1):
                level = {s: np.vstack([np.hstack([np.full((len(level[f + 1]), 1), f, dtype=np.uint8), level[f + 1]])
                                       for f in range(s, self.p - j + 1)])
                         for s in range(self.p - j + 1)}
            self._all = level[0]
            assert len(self._all) == self.total_draws
        return self._all

    def count_all(self, numbers0, flags, *, workers=0, progress=None):
        lines0 = numbers0[(flags & CHANCE) > 0].astype(np.int64)
        draws = self.all_draws0()
        out = np.empty((self.total_draws, len(self.levels)), dtype=np.int32)
        starts = list(range(0, self.total_draws, self.BLOCK))
        workers = workers or max(1, (os.cpu_count() or 2) - 1)
        if workers == 1 or len(starts) == 1:
            tables = self.build_tables(lines0)
            for s in starts:
                e = min(s + self.BLOCK, self.total_draws)
                out[s:e] = self.match_counts(draws[s:e], tables)
                if progress:
                    progress(e, self.total_draws)
            return out
        with ProcessPoolExecutor(max_workers=workers, initializer=_pool_worker_init,
                                 initargs=(self.game.name, lines0)) as pool:
            futures = {s: pool.submit(_pool_worker_block, draws[s:min(s + self.BLOCK, self.total_draws)]) for s in starts}
            done = 0
            for s in starts:
                block = futures[s].result()
                out[s:s + len(block)] = block
                done += len(block)
                if progress:
                    progress(done, self.total_draws)
        return out

    # numbering ---------------------------------------------------------------
    def draw_numbers(self, indexes):
        out = np.zeros((len(indexes), self.k), dtype=np.int64)
        for row, idx in enumerate(indexes):
            idx = int(idx)
            if not 0 <= idx < self.total_draws:
                raise ValueError(f"draw index out of range: {idx}")
            x = 0
            for pos in range(self.k):
                remaining = self.k - pos - 1
                while True:
                    block = comb(self.p - x - 1, remaining)
                    if idx < block:
                        break
                    idx -= block
                    x += 1
                out[row, pos] = x + 1
                x += 1
        return out

    def draw_index(self, numbers):
        nums = sorted(int(v) for v in numbers)
        idx, prev = 0, 0
        for pos, value in enumerate(nums):
            remaining = self.k - pos - 1
            for x in range(prev, value - 1):
                idx += comb(self.p - x - 1, remaining)
            prev = value
        return idx

    def parse_draw(self, text):
        try:
            nums = [int(p) for p in str(text).split(",")]
        except ValueError:
            nums = []
        if len(nums) != self.k or len(set(nums)) != self.k or any(not 1 <= v <= self.p for v in nums):
            raise ValueError(f"{self.game.title}: the combination must be {self.k} different numbers 1..{self.p}, "
                             f"e.g. {','.join(str(i) for i in range(1, self.k + 1))}")
        return sorted(nums)

    def masks(self, numbers0: np.ndarray) -> np.ndarray:
        if not len(numbers0):
            return np.zeros(0, dtype=np.uint64)
        return np.bitwise_or.reduce(np.left_shift(np.uint64(1), numbers0.astype(np.uint64)), axis=1)

    def matches(self, numbers0: np.ndarray, draw: Sequence[int]) -> np.ndarray:
        dm = np.uint64(0)
        for v in draw:
            dm |= np.uint64(1) << np.uint64(int(v) - 1)
        common = self.masks(numbers0) & dm
        if hasattr(np, "bitwise_count"):
            return np.bitwise_count(common).astype(np.int64)
        return np.array([bin(int(c)).count("1") for c in common], dtype=np.int64)

    def line_results(self, numbers0, flags, draw):
        m = self.matches(numbers0, draw)
        active = (flags & CHANCE) > 0
        return np.stack([active & (m == j) for j in range(self.k, self.min - 1, -1)], axis=1)


def _pool_worker_init(game_name: str, lines0: np.ndarray) -> None:
    eng = engine_for(game_name)
    _WORKER["engine"], _WORKER["tables"] = eng, eng.build_tables(lines0)


def _pool_worker_block(block0: np.ndarray) -> np.ndarray:
    eng = _WORKER["engine"]
    return eng.match_counts(block0, _WORKER["tables"]).astype(np.int32)


_ENGINES: Dict[str, Engine] = {}


def engine_for(game_name: str) -> Engine:
    from app.games import get_game

    game = get_game(game_name)
    if game.name not in _ENGINES:
        _ENGINES[game.name] = DigitEngine(game) if game.family == "digit" else PoolEngine(game)
    return _ENGINES[game.name]


def brute_force_counts(engine: Engine, numbers0: np.ndarray, flags: np.ndarray, indexes: Sequence[int]) -> np.ndarray:
    """Reference for tests: per draw, count every line's tier one by one."""
    out = np.zeros((len(indexes), len(engine.game.tiers)), dtype=np.int64)
    for row, numbers in enumerate(engine.draw_numbers(indexes)):
        out[row] = engine.line_results(numbers0, flags, numbers.tolist()).sum(axis=0)
    return out


def payout_vector(game: Game, payouts: Dict[str, float]) -> np.ndarray:
    return np.array([float(payouts[t]) for t in game.tiers], dtype=np.float64)
