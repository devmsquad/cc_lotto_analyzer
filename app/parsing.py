"""Order export (.xlsx / .csv) -> lines of one game.

Columns are found by their header (any order, extra columns allowed):
    Product Name | Straight Amount | Rumble Amount | Chance Amount | Coupons (or Numbers)
    optional: Sl.No, POS No., Order ID (or Ticket ID), Store Name, Seller Name, Seller Mobile
A file without these headers is read by position like the old analyzers (product col 4, amounts 9-11,
coupons col 14; Match5_9 .xlsx exports of a digit game: coupons col 17).

Which rows belong to the game (same as the old analyzers):
    Product Name is the game; for digit games also a row whose product is not a game (a bundle such as
    "LUCKY PACK") but names the game in another column (e.g. Bind With = "FUN 5") - old Match5_9 rule.
Coupons (same as cc_lotto): digit games "1,2,3,4,5" or "12345", one digit per part; pool games
"3,7,12,…" (empty parts ignored, order free, numbers must differ).

Which lines play which part (same as the old analyzers / cc_lotto):
    digit games: straight if Straight Amount > 0, rumble if Rumble Amount > 0, chance if Chance Amount > 0
                 (one row can play several); a row with no amount is reported, not used.
    pool games:  every row plays (the amounts are not used), as the old Power 7 analyzer.
Rows of other products are skipped (counted per product). Rows of this game whose coupon is not valid
(wrong count, out of range, repeated number in a pool game, text) are reported with row and reason.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

import numpy as np

from app.engine import CHANCE, RUMBLE, STRAIGHT
from app.games import GAMES, Game, game_for_product

MAX_INVALID_SAMPLES = 50


class FileFormatError(ValueError):
    pass


@dataclass
class Lines:
    game: str
    numbers0: np.ndarray                      # (n, size) uint8
    flags: np.ndarray                         # (n,) uint8
    details: List[Dict[str, Any]]
    rows_read: int = 0
    game_rows: int = 0
    invalid_rows: int = 0
    invalid_samples: List[Dict[str, Any]] = field(default_factory=list)
    other_products: Dict[str, int] = field(default_factory=dict)
    tables_read: List[str] = field(default_factory=list)
    source: str = "file"
    # 4 Dec 2026: sales (AED) of the game's lines that were read: file = straight + rumble + chance amounts of
    # the analysed rows; database = entry_price_aed of every not-cancelled line of the game (as cc_lotto)
    total_sales: float = 0.0

    def invalid(self, row: Any, order_id: Any, coupons: Any, reason: str) -> None:
        self.invalid_rows += 1
        if len(self.invalid_samples) < MAX_INVALID_SAMPLES:
            self.invalid_samples.append({"row": row, "order_id": plain(order_id), "coupons": plain(coupons),
                                         "reason": reason})


HEADERS = {
    "sl_no": ("sl no", "sl", "serial no", "s no"),
    "pos_no": ("pos no", "pos id", "pos"),
    "order_id": ("order id", "ticket id", "order"),
    "product_name": ("product name", "product", "game", "game name"),
    "store_name": ("store name", "store", "merchant name"),
    "seller_name": ("seller name", "seller"),
    "seller_mobile": ("seller mobile", "mobile", "phone"),
    "straight_amount": ("straight amount", "straight"),
    "rumble_amount": ("rumble amount", "rumble"),
    "chance_amount": ("chance amount", "chance"),
    "numbers": ("coupons", "coupon", "numbers", "number"),
}
POSITIONS = {"sl_no": 0, "pos_no": 1, "order_id": 2, "product_name": 3, "store_name": 4, "seller_name": 5,
             "seller_mobile": 6, "straight_amount": 8, "rumble_amount": 9, "chance_amount": 10, "numbers": 13}


def _h(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def column_map(header: Tuple[Any, ...], positions: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    names = [_h(v) for v in header]
    found: Dict[str, int] = {}
    for key, options in HEADERS.items():
        for opt in options:
            if opt in names:
                found[key] = names.index(opt)
                break
    if "product_name" in found and "numbers" in found:
        return found
    return dict(positions or POSITIONS)


def plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def amount(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        v = float(str(value).replace(",", "").strip())
    except ValueError:
        return 0.0
    return v if v == v else 0.0


def parse_coupon(game: Game, value: Any) -> Tuple[Optional[List[int]], str]:
    text = str(value if value is not None else "").strip().strip('"').strip("'")
    if not text:
        return None, "no numbers"
    parts = [p.strip().strip('"').strip("'") for p in text.split(",")]
    if game.family == "digit":
        if len(parts) == 1 and parts[0].isdigit() and len(parts[0]) == game.size:
            parts = list(parts[0])                   # "12345" (cc_lotto accepts it)
        pattern = r"\d"                              # one digit per part, as cc_lotto / old Match5_9
    else:
        parts = [p for p in parts if p]             # "1,2,3,4,5,6," (cc_lotto ignores empty parts)
        pattern = r"\d{1,2}"
    if any(not re.fullmatch(pattern, p) for p in parts):
        bad = next(p for p in parts if not re.fullmatch(pattern, p))
        if game.family == "digit" and re.fullmatch(r"\d+", bad):
            return None, "digits must be 0-9"
        return None, f"'{bad}' is not a number"
    nums = [int(p) for p in parts]
    if len(nums) != game.size:
        return None, f"{len(nums)} numbers, need {game.size}"
    if game.family == "digit":
        if any(n > 9 for n in nums):
            return None, "digits must be 0-9"
    else:
        if any(not 1 <= n <= game.pool_max for n in nums):
            return None, f"numbers must be 1..{game.pool_max}"
        if len(set(nums)) != game.size:
            return None, "a number is repeated"
    return nums, ""


def _rows_xlsx(data: bytes) -> Iterable[Tuple[Any, ...]]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise FileFormatError(f"Cannot read the Excel file: {exc}") from None
    try:
        for row in wb.active.iter_rows(values_only=True):
            yield tuple(row)
    finally:
        wb.close()


def _rows_csv(data: bytes) -> Iterable[Tuple[Any, ...]]:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise FileFormatError("Cannot read the CSV file (not UTF-8)")
    for row in csv.reader(io.StringIO(text)):
        yield tuple(row)


@dataclass
class Table:
    """A file read once (an .xlsx of 1 lakh rows takes seconds to read; game detection and parsing share it)."""
    ext: str
    header: Tuple[Any, ...]
    rows: List[Tuple[Any, ...]]


def read_table(filename: str, data: bytes) -> Table:
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext == "xlsx":
        rows = iter(_rows_xlsx(data))
    elif ext == "csv":
        rows = iter(_rows_csv(data))
    else:
        raise FileFormatError("Only .xlsx and .csv files are supported.")
    header = next(rows, None)
    if header is None:
        raise FileFormatError("The file is empty.")
    return Table(ext, header, list(rows))


def read_rows(filename: str, data: Union[bytes, Table], game: Optional[Game] = None
              ) -> Tuple[Dict[str, int], Iterable[Tuple[int, Tuple[Any, ...]]]]:
    table = data if isinstance(data, Table) else read_table(filename, data)
    positions = dict(POSITIONS)
    if table.ext == "xlsx" and game is not None and game.family == "digit":
        positions["numbers"] = 16                    # old Match5_9 .xlsx layout
    return column_map(table.header, positions), ((i, r) for i, r in enumerate(table.rows, start=2))


def products_in_file(filename: str, data: Union[bytes, Table]) -> Counter:
    cols, rows = read_rows(filename, data)
    c: Counter = Counter()
    for _, row in rows:
        v = row[cols["product_name"]] if len(row) > cols["product_name"] else None
        if v in (None, ""):
            continue
        found = game_for_product(v)
        if found is None:                            # bundle row naming a digit game in another column
            found = next((g for g in (game_for_product(x) for x in row if isinstance(x, str))
                          if g is not None and GAMES[g].family == "digit"), None)
        c[found or f"other:{str(v).strip()}"] += 1
    return c


def row_is_game(game: Game, row: Tuple[Any, ...], product: Any) -> bool:
    found = game_for_product(product)
    if found is not None or game.family != "digit":
        return found == game.name
    return any(game_for_product(v) == game.name for v in row if isinstance(v, str))   # bundle row


def parse_file(game: Game, filename: str, data: Union[bytes, Table]) -> Lines:
    cols, rows = read_rows(filename, data, game)
    numbers: List[List[int]] = []
    flags: List[int] = []
    details: List[Dict[str, Any]] = []
    out = Lines(game=game.name, numbers0=np.zeros((0, game.size), dtype=np.uint8),
                flags=np.zeros(0, dtype=np.uint8), details=details)
    others: Counter = Counter()

    def cell(row, key):
        i = cols.get(key)
        return row[i] if i is not None and len(row) > i else None

    for line_no, row in rows:
        out.rows_read += 1
        if not any(v not in (None, "") for v in row):
            continue
        product = cell(row, "product_name")
        if not row_is_game(game, row, product):
            if product not in (None, ""):
                others[str(product).strip()] += 1
            continue
        out.game_rows += 1
        nums, reason = parse_coupon(game, cell(row, "numbers"))
        if nums is None:
            out.invalid(line_no, cell(row, "order_id"), cell(row, "numbers"), reason)
            continue
        if game.family == "digit":
            f = ((STRAIGHT if amount(cell(row, "straight_amount")) > 0 else 0)
                 | (RUMBLE if amount(cell(row, "rumble_amount")) > 0 else 0)
                 | (CHANCE if amount(cell(row, "chance_amount")) > 0 else 0))
            if not f:
                out.invalid(line_no, cell(row, "order_id"), cell(row, "numbers"),
                            "no straight / rumble / chance amount")
                continue
            numbers.append(nums)
        else:
            f = CHANCE
            numbers.append(sorted(n - 1 for n in nums))
        flags.append(f)
        out.total_sales += (amount(cell(row, "straight_amount")) + amount(cell(row, "rumble_amount"))
                            + amount(cell(row, "chance_amount")))
        d = {k: plain(cell(row, k)) for k in POSITIONS if k != "numbers"}
        d["numbers"] = ",".join(str(n) for n in nums)
        details.append(d)
    if numbers:
        out.numbers0 = np.array(numbers, dtype=np.uint8)
        out.flags = np.array(flags, dtype=np.uint8)
    out.other_products = dict(others)
    return out
