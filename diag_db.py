"""Where does an analyze-db request spend its time? Run on the analyzer server, in the analyzer folder:

    .\\venv\\Scripts\\python.exe diag_db.py fun5 2026-12-01

Prints the time of every step (connect, payouts, columns, SELECT per table, reading the rows, counting).
Reads only; shows no password and no customer data.
"""

import os
import sys
import time
from datetime import date, timedelta

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import db_source, engine, service, settings  # noqa: E402
from app.games import get_game  # noqa: E402

game = get_game(sys.argv[1] if len(sys.argv) > 1 else "fun5")
day = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else date.today()
T = time.perf_counter


def step(name, t0, extra=""):
    print(f"{name:42} {T() - t0:8.2f} s  {extra}", flush=True)


print(f"game {game.name}, draw_date {day}, database {'set' if settings.LOTTO_DATABASE_URL else 'NOT SET'}\n")
t = T(); q = db_source.psycopg_query(settings.LOTTO_DATABASE_URL); step("connect", t)
t = T(); q("SELECT 1", {}); step("round trip (SELECT 1)", t)
t = T(); service.saved_payouts(); step("saved payouts (game_settings)", t)

for d in (day - timedelta(days=1), day):
    table = db_source.table_for(d)
    t = T(); cols = db_source._columns(q, table); step(f"columns of {table}", t, f"{len(cols)} columns")
    if not cols:
        continue
    t = T(); n = q(f'SELECT count(*) AS n FROM "{table}"', {})[0]["n"]; step(f"count(*) {table}", t, f"{n} rows in table")
    where = 'COALESCE("draw_date", %(table_day)s) = %(draw_date)s' if "draw_date" in cols else "%(table_day)s = %(draw_date)s"
    sql = db_source._select(cols, table, where)
    t = T(); rows = q(sql, {"game": game.name, "table_day": d, "draw_date": day}); step(f"SELECT {game.name} lines", t, f"{len(rows)} rows")
    t = T(); plan = q("EXPLAIN (ANALYZE, BUFFERS) " + sql, {"game": game.name, "table_day": d, "draw_date": day})
    step("  same SELECT inside the DB only", t, "(EXPLAIN ANALYZE)")
    for r in plan[-3:]:
        print("     ", list(r.values())[0])

t = T(); lines = db_source.load_lines(game, q, draw_date=day); step("load_lines (SELECT + parse)", t, f"{len(lines.numbers0)} lines")
t = T(); eng = engine.engine_for(game.name); counts = eng.count_all(lines.numbers0, lines.flags, workers=settings.WORKERS)
step("counting all draws", t, f"{eng.total_draws} draws, workers={settings.WORKERS or 'auto'}")
t = T(); r = service.analyze_db("diag-user", {"game": game.name, "draw_date": day.isoformat()})
step("FULL analyze-db (what the API does)", t, f"{r['metadata'].get('total_coupons', '')} coupons")
service.clear("diag-user")
q("SELECT 1", {})
print("\nqueued analyses / other runs:", service.read_progress(None))
