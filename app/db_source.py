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

1 Dec 2026 - small transfer: the analysis needs only the numbers and the entry types, so a table with an "id"
column is read with ONE value per table: string_agg of "id-step<US>number<US>flags" (about 14 bytes a line
instead of ~200; 54,000 lines took 236 s over the slow link to the DB server). Ticket / POS / store details
are read later, only for the lines of a draw someone opens (load_details). Tables without "id": old full read.

Settings: LOTTO_DATABASE_URL=postgresql://user:pass@host:5432/cherrydb  (a read-only user is enough).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from app import settings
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
              col("sold_at", "NULL"), col("draw_date", "NULL"), col("entry_index", "NULL"),
              f'{_price_sql(cols)} AS "line_price"']
    active = []
    if "is_active" in cols:
        active.append('COALESCE("is_active", TRUE)')
    if "mode" in cols:
        active.append("LOWER(TRIM(COALESCE(\"mode\", ''))) NOT IN (" + ", ".join(f"'{m}'" for m in CANCELLED_MODES) + ")")
    cond = " AND ".join(["\"game_name\" = %(game)s"] + active + [where])
    order = '"sold_at", "ticket_id", "entry_index"' if "entry_index" in cols and "sold_at" in cols else '"ticket_id"'
    return f'SELECT {", ".join(fields)} FROM "{table}" WHERE {cond} ORDER BY {order}'


US, RS = "\x1f", "\x1e"          # unit / record separators inside the packed value
DETAIL_COLUMNS = ("ticket_id", "pos_id", "entry_type", "line_straight_amount", "line_rumble_amount",
                  "line_chance_amount", "merchant_name", "supervisor", "phone_number", "sold_at", "draw_date")


def _flag_sql(cols: Dict[str, str], game: Game) -> str:
    """Same rule as the Python reader: the line's 1/0 amounts, else its entry_type."""
    if game.family != "digit":
        return str(CHANCE)
    amt = lambda c: f'COALESCE("{c}", 0)' if c in cols else "0"  # noqa: E731
    amounts = (f"(CASE WHEN {amt('line_straight_amount')} > 0 THEN {STRAIGHT} ELSE 0 END"
               f" | CASE WHEN {amt('line_rumble_amount')} > 0 THEN {RUMBLE} ELSE 0 END"
               f" | CASE WHEN {amt('line_chance_amount')} > 0 THEN {CHANCE} ELSE 0 END)")
    et = 'LOWER(TRIM(COALESCE("entry_type"::text, \'\')))' if "entry_type" in cols else "''"
    by_type = (f"CASE {et} WHEN 'straight' THEN {STRAIGHT} WHEN 'str' THEN {STRAIGHT} "
               f"WHEN 'rumble' THEN {RUMBLE} WHEN 'chance' THEN {CHANCE} ELSE 0 END")
    return f"COALESCE(NULLIF({amounts}, 0), {by_type})"


def _price_sql(cols: Dict[str, str]) -> str:
    """Line price (AED) as cc_lotto counts sales: entry_price_aed, else the default entry price (4 Dec 2026)."""
    default = f"{float(settings.DEFAULT_ENTRY_PRICE)}::double precision"
    if "entry_price_aed" not in cols:
        return default
    return f'CASE WHEN COALESCE("entry_price_aed", 0) > 0 THEN "entry_price_aed"::double precision ELSE {default} END'


def _packed_select(cols: Dict[str, str], table: str, where: str, game: Game) -> str:
    inner = _select(cols, table, where)
    cond = inner.split(" WHERE ", 1)[1].rsplit(" ORDER BY ", 1)[0]
    num = 'REPLACE(REPLACE(COALESCE("number"::text, \'\'), chr(30), \' \'), chr(31), \' \')'
    return (f'SELECT count(*) AS n, COALESCE(SUM(p), 0) AS sales, '
            f'string_agg(d::text || chr(31) || num || chr(31) || f::text, chr(30) ORDER BY id) AS packed '
            f'FROM (SELECT "id" AS id, "id" - LAG("id", 1, 0::bigint) OVER (ORDER BY "id") AS d, {num} AS num, '
            f'{_flag_sql(cols, game)} AS f, {_price_sql(cols)} AS p FROM "{table}" WHERE {cond}) s')


def detail_of(game: Game, row: Dict[str, Any], numbers: str) -> Dict[str, Any]:
    return {
        "sl_no": None, "pos_no": plain(row.get("pos_id")), "order_id": plain(row.get("ticket_id")),
        "product_name": game.title, "store_name": plain(row.get("merchant_name")),
        "seller_name": plain(row.get("supervisor")), "seller_mobile": plain(row.get("phone_number")),
        "straight_amount": float(row.get("line_straight_amount") or 0),
        "rumble_amount": float(row.get("line_rumble_amount") or 0),
        "chance_amount": float(row.get("line_chance_amount") or 0),
        "numbers": numbers, "entry_type": plain(row.get("entry_type")), "sold_at": plain(row.get("sold_at")),
        "draw_date": plain(row.get("draw_date")),
    }


def load_details(q: Query, game: Game, table: str, ids: Sequence[int]) -> Dict[int, Dict[str, Any]]:
    """id -> the detail fields of those lines (for the winners of one draw)."""
    cols = _columns(q, table)
    fields = ", ".join(f'"{c}"' if c in cols else f'NULL AS "{c}"' for c in DETAIL_COLUMNS)
    out: Dict[int, Dict[str, Any]] = {}
    ids = list(ids)
    for i in range(0, len(ids), 5000):
        for row in q(f'SELECT "id", {fields} FROM "{table}" WHERE "id" = ANY(%(ids)s)', {"ids": ids[i:i + 5000]}):
            out[int(row["id"])] = row
    return out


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
        if "id" in cols:                       # small transfer; details later (load_details)
            got = q(_packed_select(cols, table, sql_where, game), {"game": game.name, "table_day": day, **params})
            packed = (got[0].get("packed") if got else None) or ""
            lines.total_sales += float((got[0].get("sales") if got else 0) or 0)
            line_id = 0
            for item in packed.split(RS) if packed else []:
                step_text, number, flag_text = item.split(US)
                line_id += int(step_text)
                lines.rows_read += 1
                lines.game_rows += 1
                nums, reason = parse_coupon(game, number)
                ref = f"{table}#id={line_id}"
                if nums is None:
                    lines.invalid(ref, None, number, reason)
                    continue
                f = int(flag_text or 0)
                if game.family == "digit":
                    if not f:
                        lines.invalid(ref, None, number, "no straight / rumble / chance entry")
                        continue
                    numbers.append(nums)
                else:
                    f = CHANCE
                    numbers.append(sorted(n - 1 for n in nums))
                flags.append(f)
                lines.details.append({"product_name": game.title, "numbers": ",".join(str(n) for n in nums),
                                      "_table": table, "_id": line_id})
            continue
        for row in q(_select(cols, table, sql_where), {"game": game.name, "table_day": day, **params}):
            lines.rows_read += 1
            lines.game_rows += 1
            lines.total_sales += float(row.get("line_price") or 0)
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
            lines.details.append(detail_of(game, row, ",".join(str(n) for n in nums)))
    if numbers:
        lines.numbers0 = np.array(numbers, dtype=np.uint8)
        lines.flags = np.array(flags, dtype=np.uint8)
    lines.tables_read = tables_read
    return lines
