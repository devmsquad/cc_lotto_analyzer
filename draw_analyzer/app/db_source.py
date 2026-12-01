"""Lines of one game straight from the cc_lotto database (read only).

cc_lotto keeps one table per SALE day, number_game_DDMMYYYY (Dubai date), one row per line:
    game_name, ticket_id, pos_id, number ("1,2,3,4,5"; xtreme6 sorted "3,7,9,…"), entry_type,
    line_straight_amount / line_rumble_amount / line_chance_amount (1/0 flags), draw_date, sold_at,
    is_active, mode (cancelled lines: is_active false or mode cancelled/void/…)

Two ways to choose the lines:
    draw_date        every line whose draw_date is that day (a ticket sold after the cut-off of day D-1
                     is for day D, so the tables of D-1 and D are read). cc_lotto writes draw_date at sale
                     time from its draw schedule; a row without draw_date counts for its table's day
                     (same fallback as cc_lotto's ticket reader);
    start / end      every line sold in [start, end) (sold_at; end not included, as cc_lotto).
Cancelled lines are left out, as in cc_lotto's own analyzer.

Settings: LOTTO_DATABASE_URL=postgresql://user:pass@host:5432/cherrydb  (a read-only user is enough).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from app.engine import CHANCE, RUMBLE, STRAIGHT
from app.games import Game
from app.parsing import Lines, parse_coupon, plain

DUBAI = timezone(timedelta(hours=4))
CANCELLED_MODES = ("cancelled", "canceled", "cancel", "void", "voided", "inactive")
NEEDED = ("game_name", "ticket_id", "number")

Query = Callable[[str, Dict[str, Any]], List[Dict[str, Any]]]


class DBSourceError(ValueError):
    pass


def psycopg_query(dsn: str) -> Query:
    """A query function on a real connection (psycopg 3)."""
    import re

    import psycopg
    from psycopg.rows import dict_row

    dsn = re.sub(r"^postgres(?:ql)?\+\w+://", "postgresql://", dsn.strip().strip('"').strip("'"))  # SQLAlchemy URLs too
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=10)  # no endless wait

    def run(sql: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall()) if cur.description else []

    run.close = conn.close  # type: ignore[attr-defined]
    return run


def load_saved_payouts(q: Query) -> Optional[Dict[str, Any]]:
    """Payouts the admin saved in cc_lotto: game_settings.payout_config_by_game of the first row (the row
    cc_lotto itself reads), e.g. {"fun5": {"straight_5_payout": 40000, "chance_5_payout": 8000, ...}}.
    None when cc_lotto has no saved settings yet."""
    cols = q("SELECT column_name FROM information_schema.columns "
             "WHERE table_schema = ANY (current_schemas(false)) AND table_name = 'game_settings'", {})
    names = {r["column_name"] for r in cols}
    if "payout_config_by_game" not in names:
        return None
    updated = '"updated_at"' if "updated_at" in names else "NULL"
    rows = q(f'SELECT "payout_config_by_game"::text AS cfg, {updated} AS updated_at FROM "game_settings" '
             'ORDER BY "id" ASC LIMIT 1', {})
    if not rows:
        return None
    import json

    try:
        cfg = json.loads(rows[0]["cfg"] or "{}")
    except ValueError:
        cfg = {}
    by_game = {str(k).strip().lower(): v for k, v in (cfg if isinstance(cfg, dict) else {}).items() if isinstance(v, dict)}
    updated_at = rows[0].get("updated_at")
    return {"payouts": by_game, "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at}


def table_for(day: date) -> str:
    return f"number_game_{day.strftime('%d%m%Y')}"


def _columns(q: Query, table: str) -> Dict[str, str]:
    rows = q("SELECT column_name, data_type FROM information_schema.columns "
             "WHERE table_schema = ANY (current_schemas(false)) AND table_name = %(t)s", {"t": table})
    return {r["column_name"]: r["data_type"] for r in rows}


def _select(cols: Dict[str, str], table: str, where: str) -> str:
    def col(name: str, fallback: str) -> str:
        return f'"{name}"' if name in cols else f"{fallback} AS \"{name}\""

    fields = [col("ticket_id", "NULL"), col("pos_id", "NULL"), col("number", "NULL"), col("entry_type", "NULL"),
              col("line_straight_amount", "0"), col("line_rumble_amount", "0"), col("line_chance_amount", "0"),
              col("merchant_name", "NULL"), col("supervisor", "NULL"), col("phone_number", "NULL"),
              col("sold_at", "NULL"), col("draw_date", "NULL"), col("entry_index", "NULL")]
    active = []
    if "is_active" in cols:
        active.append('COALESCE("is_active", TRUE)')
    if "mode" in cols:
        active.append("LOWER(TRIM(COALESCE(\"mode\", ''))) NOT IN (" + ", ".join(f"'{m}'" for m in CANCELLED_MODES) + ")")
    cond = " AND ".join(["\"game_name\" = %(game)s"] + active + [where])
    order = '"sold_at", "ticket_id", "entry_index"' if "entry_index" in cols and "sold_at" in cols else '"ticket_id"'
    return f'SELECT {", ".join(fields)} FROM "{table}" WHERE {cond} ORDER BY {order}'


def load_lines(game: Game, q: Query, *, draw_date: Optional[date] = None,
               start: Optional[datetime] = None, end: Optional[datetime] = None) -> Lines:
    if (draw_date is None) == (start is None or end is None):
        raise DBSourceError("Give either draw_date, or start_datetime and end_datetime.")
    if draw_date is not None:
        days: Sequence[date] = [draw_date - timedelta(days=1), draw_date]
        where, params = 'COALESCE("draw_date", %(table_day)s) = %(draw_date)s', {"draw_date": draw_date}
    else:
        if end <= start:
            raise DBSourceError("end_datetime must be after start_datetime.")
        s = start.astimezone(DUBAI).date()
        e = (end - timedelta(microseconds=1)).astimezone(DUBAI).date()      # end is not included
        if (e - s).days > 62:
            raise DBSourceError("At most 62 days at once.")
        days = [s + timedelta(days=i) for i in range((e - s).days + 1)]
        where, params = '"sold_at" >= %(start)s AND "sold_at" < %(end)s', {"start": start, "end": end}

    lines = Lines(game=game.name, numbers0=np.zeros((0, game.size), dtype=np.uint8),
                  flags=np.zeros(0, dtype=np.uint8), details=[], source="database")
    numbers: List[List[int]] = []
    flags: List[int] = []
    tables_read: List[str] = []
    for day in days:
        table = table_for(day)
        cols = _columns(q, table)
        if not cols:
            continue
        missing = [c for c in NEEDED if c not in cols]
        if draw_date is None and "sold_at" not in cols:
            missing.append("sold_at")
        if missing:
            raise DBSourceError(f"Table {table} has no column {', '.join(missing)}; use the other way to choose lines.")
        tables_read.append(table)
        sql_where = where if "draw_date" in cols or draw_date is None else where.replace('"draw_date"', "NULL::date")
        for row in q(_select(cols, table, sql_where), {"game": game.name, "table_day": day, **params}):
            lines.rows_read += 1
            lines.game_rows += 1
            nums, reason = parse_coupon(game, row.get("number"))
            ref = f"{table}/{row.get('ticket_id')}#{row.get('entry_index') or ''}"
            if nums is None:
                lines.invalid(ref, row.get("ticket_id"), row.get("number"), reason)
                continue
            if game.family == "digit":
                f = ((STRAIGHT if float(row.get("line_straight_amount") or 0) > 0 else 0)
                     | (RUMBLE if float(row.get("line_rumble_amount") or 0) > 0 else 0)
                     | (CHANCE if float(row.get("line_chance_amount") or 0) > 0 else 0))
                if not f:  # older rows without the flags: the line's entry type
                    f = {"straight": STRAIGHT, "str": STRAIGHT, "rumble": RUMBLE, "chance": CHANCE}.get(
                        str(row.get("entry_type") or "").strip().lower(), 0)
                if not f:
                    lines.invalid(ref, row.get("ticket_id"), row.get("number"), "no straight / rumble / chance entry")
                    continue
                numbers.append(nums)
            else:
                f = CHANCE
                numbers.append(sorted(n - 1 for n in nums))
            flags.append(f)
            lines.details.append({
                "sl_no": None, "pos_no": plain(row.get("pos_id")), "order_id": plain(row.get("ticket_id")),
                "product_name": game.title, "store_name": plain(row.get("merchant_name")),
                "seller_name": plain(row.get("supervisor")), "seller_mobile": plain(row.get("phone_number")),
                "straight_amount": float(row.get("line_straight_amount") or 0),
                "rumble_amount": float(row.get("line_rumble_amount") or 0),
                "chance_amount": float(row.get("line_chance_amount") or 0),
                "numbers": ",".join(str(n) for n in nums),
                "entry_type": plain(row.get("entry_type")), "sold_at": plain(row.get("sold_at")),
                "draw_date": plain(row.get("draw_date")),
            })
    if numbers:
        lines.numbers0 = np.array(numbers, dtype=np.uint8)
        lines.flags = np.array(flags, dtype=np.uint8)
    lines.tables_read = tables_read
    return lines
