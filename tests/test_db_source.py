"""POST /api/analyze-db/ logic against a real Postgres with cc_lotto-shaped number_game_DDMMYYYY tables.

Needs a local test Postgres; set ANALYZER_TEST_PG=<path to a tiny client module with Conn(db).query(sql)>
(the repo's tools use minipg). Skipped otherwise. A fake query function covers the same logic without it."""
import importlib.util
import json
import os
import random
import re
from datetime import date, datetime, timedelta, timezone

import pytest

from app import db_source, service, settings
from app.engine import CHANCE, RUMBLE, STRAIGHT, engine_for
from app.games import get_game
from tests.helpers import random_line, reference_counts

DUBAI = timezone(timedelta(hours=4))
D = date(2026, 11, 30)


@pytest.fixture(autouse=True)
def jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(settings, "WORKERS", 2)


def seed_rows():
    """rows per table day; each row a dict like cc_lotto writes it"""
    r = random.Random(3)
    tables = {D - timedelta(days=1): [], D: [], D + timedelta(days=1): []}
    n = 0
    for day, rows in tables.items():
        for game in ("fun5", "lucky3", "xtreme6"):
            g = get_game(game)
            for i in range(120):
                n += 1
                nums = random_line(g, r)
                if g.family == "pool":
                    nums = sorted(nums)
                s, ru, c = (r.random() < .5, r.random() < .4, r.random() < .5) if g.family == "digit" else (0, 0, 1)
                if g.family == "digit" and not (s or ru or c):
                    c = True
                sold = datetime(day.year, day.month, day.day, 8 + i % 14, i % 60, tzinfo=DUBAI)
                draw = day if sold.hour < 21 else day + timedelta(days=1)   # after 21:00 -> next draw
                rows.append({"game_name": game, "ticket_id": f"T{n}", "entry_index": 1, "pos_id": f"P{i % 5}",
                             "number": ",".join(map(str, nums)), "entry_type": "chance",
                             "line_straight_amount": 5.0 * s, "line_rumble_amount": 5.0 * ru,
                             "line_chance_amount": 5.0 * c, "merchant_name": "M", "supervisor": "S",
                             "phone_number": "0", "sold_at": sold, "draw_date": draw, "is_active": True,
                             "mode": "pending"})
        rows[0]["is_active"] = False                     # cancelled
        rows[1]["mode"] = "Cancelled"                    # cancelled
        rows[2]["draw_date"] = None                      # old row: counts for its table day
        rows[3]["line_straight_amount"] = rows[3]["line_rumble_amount"] = rows[3]["line_chance_amount"] = 0
        rows[3]["entry_type"] = "rumble"                 # old row: flag from entry_type
    return tables


def expected(tables, game, keep):
    g = get_game(game)
    lines, flags = [], []
    for day, rows in tables.items():
        for row in rows:
            if row["game_name"] != game or not row["is_active"] or row["mode"].lower() == "cancelled":
                continue
            if not keep(day, row):
                continue
            nums = [int(x) for x in row["number"].split(",")]
            f = ((STRAIGHT if row["line_straight_amount"] else 0) | (RUMBLE if row["line_rumble_amount"] else 0)
                 | (CHANCE if row["line_chance_amount"] else 0)) if g.family == "digit" else CHANCE
            if g.family == "digit" and not f:
                f = {"straight": STRAIGHT, "rumble": RUMBLE, "chance": CHANCE}[row["entry_type"]]
            lines.append(nums)
            flags.append(f)
    return lines, flags


def fake_query(tables):
    """Runs the SQL db_source writes, in Python (column list + WHERE on game / active / dates)."""
    cols = list(next(iter(tables.values()))[0])

    def q(sql, params):
        if "information_schema" in sql:
            day = next((d for d in tables if db_source.table_for(d) == params["t"]), None)
            return [{"column_name": c, "data_type": "x"} for c in cols] if day else []
        table = re.search(r'FROM "(number_game_\d+)"', sql).group(1)
        day = next(d for d in tables if db_source.table_for(d) == table)
        out = []
        for row in tables[day]:
            if row["game_name"] != params["game"] or not row["is_active"]:
                continue
            if row["mode"].strip().lower() in db_source.CANCELLED_MODES:
                continue
            if "draw_date" in params and (row["draw_date"] or params["table_day"]) != params["draw_date"]:
                continue
            if "start" in params and not (params["start"] <= row["sold_at"] < params["end"]):
                continue
            out.append(row)
        return out
    return q


def pg_query_factory():
    path = os.environ.get("ANALYZER_TEST_PG")
    if not path or not os.path.exists(path):
        return None
    spec = importlib.util.spec_from_file_location("minipg", path)
    mp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mp)
    try:
        admin = mp.Conn("postgres")
    except Exception:  # noqa: BLE001
        return None
    admin.query("DROP DATABASE IF EXISTS analyzer_test")
    admin.query("CREATE DATABASE analyzer_test")
    admin.close()
    c = mp.Conn("analyzer_test")
    tables = seed_rows()
    for day, rows in tables.items():
        t = db_source.table_for(day)
        c.query(f'''CREATE TABLE "{t}" (id BIGSERIAL PRIMARY KEY, game_name VARCHAR(32) NOT NULL, ticket_id VARCHAR(64),
            entry_index INT, pos_id VARCHAR(64), number VARCHAR(64), entry_type VARCHAR(32),
            line_straight_amount DOUBLE PRECISION NOT NULL, line_rumble_amount DOUBLE PRECISION NOT NULL,
            line_chance_amount DOUBLE PRECISION NOT NULL, merchant_name VARCHAR(256), supervisor VARCHAR(128),
            phone_number VARCHAR(64), sold_at TIMESTAMPTZ NOT NULL, draw_date DATE NULL, is_active BOOLEAN NOT NULL,
            mode VARCHAR(64) NOT NULL)''')
        for row in rows:
            names = ", ".join(f'"{k}"' for k in row)
            c.query(f'INSERT INTO "{t}" ({names}) VALUES ({", ".join(mp.lit(v) for v in row.values())})')

    def factory():
        conn = mp.Conn("analyzer_test")

        def run(sql, params):
            text = re.sub(r"%\((\w+)\)s", lambda m: mp.lit(params[m.group(1)]), sql)
            rows, _ = conn.query(text)
            return [dict(zip(r._names, r)) for r in rows]
        run.close = conn.close
        return run
    return factory, tables


SOURCES = ["fake", "postgres"]


@pytest.fixture(scope="module")
def postgres():
    return pg_query_factory()          # seeded once


@pytest.fixture(params=SOURCES)
def source(request, postgres):
    if request.param == "fake":
        tables = seed_rows()
        return (lambda: fake_query(tables)), tables
    if postgres is None:
        pytest.skip("no test Postgres (ANALYZER_TEST_PG)")
    return postgres


def check(name, res, lines, flags):
    g, e = get_game(name), engine_for(name)
    json.dumps(res)                                    # the API sends it as JSON
    assert res["metadata"]["lines"] == len(lines) and res["count"] == e.total_draws
    for row in res["results"][:25] + res["results"][-10:]:
        draw = [int(x) for x in row["combo_str"].split(",")]
        assert [row["counts"][t] for t in g.tiers] == reference_counts(g, lines, flags, draw).tolist()


@pytest.mark.parametrize("name", ["fun5", "lucky3", "xtreme6"])
def test_by_draw_date(source, name, monkeypatch):
    factory, tables = source
    monkeypatch.setattr(service, "_default_query", factory)      # winners read their details from the same DB
    res = service.analyze_db("u1", {"game": name, "draw_date": D.isoformat()}, page_size=400, query_factory=factory)
    lines, flags = expected(tables, name, lambda day, row: (row["draw_date"] or day) == D)
    assert res["metadata"]["tables_read"] == [db_source.table_for(D - timedelta(days=1)), db_source.table_for(D)]
    check(name, res, lines, flags)
    # winners come back with the ticket ids from the database
    g = get_game(name)
    draw = lines[0] if g.family == "digit" else sorted(lines[0])
    w = service.winners("u1", ",".join(map(str, draw)), g.tiers[-1] if g.family == "pool" else "chance")
    assert all(x["order_id"].startswith("T") for x in w["winners"])
    assert w["winners"] and all(x["pos_no"] and x["numbers"] for x in w["winners"])


@pytest.mark.parametrize("name", ["fun5", "lucky3", "xtreme6"])        # the seeded games
def test_packed_read_equals_full_read(postgres, name, monkeypatch):
    """1 Dec 2026: the small packed transfer gives exactly the lines / flags / invalid rows of the full read."""
    if postgres is None:
        pytest.skip("no test Postgres (ANALYZER_TEST_PG)")
    factory, _ = postgres
    g = get_game(name)
    packed = db_source.load_lines(g, factory(), draw_date=D)
    real_columns = db_source._columns
    monkeypatch.setattr(db_source, "_columns", lambda q, t: {k: v for k, v in real_columns(q, t).items() if k != "id"})
    full = db_source.load_lines(g, factory(), draw_date=D)
    monkeypatch.setattr(db_source, "_columns", real_columns)
    key = lambda L: sorted(zip(map(tuple, L.numbers0.tolist()), L.flags.tolist()))  # noqa: E731
    assert len(packed.numbers0) == len(full.numbers0) > 0
    assert key(packed) == key(full)
    assert (packed.rows_read, packed.game_rows, packed.invalid_rows) == (full.rows_read, full.game_rows, full.invalid_rows)
    # details filled later are the same as the full read's
    q = factory()
    by_table = {}
    for d in packed.details:
        by_table.setdefault(d["_table"], []).append(d["_id"])
    got = {}
    for t, ids in by_table.items():
        for i, row in db_source.load_details(q, g, t, ids).items():
            got[(t, i)] = row
    filled = sorted((db_source.detail_of(g, got[(d["_table"], d["_id"])], d["numbers"])["order_id"], d["numbers"]) for d in packed.details)
    assert filled == sorted((d["order_id"], d["numbers"]) for d in full.details)


def test_by_time_window(source):
    factory, tables = source
    start = datetime(2026, 11, 29, 21, 0, tzinfo=DUBAI)
    end = datetime(2026, 11, 30, 12, 0, tzinfo=DUBAI)
    res = service.analyze_db("u1", {"game": "fun5", "start_datetime": start.isoformat(), "end_datetime": end.isoformat()},
                             page_size=300, query_factory=factory)
    lines, flags = expected(tables, "fun5", lambda day, row: start <= row["sold_at"] < end)
    check("fun5", res, lines, flags)


@pytest.mark.parametrize("body,field", [
    ({"game": "fun5"}, "draw_date"),
    ({"game": "fun5", "draw_date": "30-11-2026"}, "draw_date"),
    ({"game": "power7", "draw_date": "2026-11-30"}, "game"),
    ({"game": "nope", "draw_date": "2026-11-30"}, "game"),
    ({"game": "fun5", "draw_date": "2026-11-30", "budget": -5}, "budget"),
])
def test_validation(body, field):
    with pytest.raises(service.ServiceError) as exc:
        service.analyze_db("u1", body, query_factory=lambda: fake_query(seed_rows()))
    assert field in [e["field"] for e in exc.value.errors]


def test_window_errors_and_empty_day():
    tables = seed_rows()
    t0 = "2026-11-30T10:00:00+04:00"
    for body in ({"game": "fun5", "start_datetime": t0, "end_datetime": t0},
                 {"game": "fun5", "start_datetime": "2026-01-01T00:00:00+04:00", "end_datetime": t0}):
        with pytest.raises(service.ServiceError) as exc:
            service.analyze_db("u1", body, query_factory=lambda: fake_query(tables))
        assert exc.value.code == "INVALID_SOURCE"
    with pytest.raises(service.ServiceError) as exc:
        service.analyze_db("u1", {"game": "4ball", "draw_date": "2026-11-30"}, query_factory=lambda: fake_query(tables))
    assert exc.value.code == "NO_VALID_COUPONS"


def test_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "LOTTO_DATABASE_URL", "")
    with pytest.raises(service.ServiceError) as exc:
        service.analyze_db("u1", {"game": "fun5", "draw_date": "2026-11-30"})
    assert exc.value.status == 503 and exc.value.code == "DB_NOT_CONFIGURED"


def test_db_error_never_logs_the_password(monkeypatch, caplog):
    monkeypatch.setattr(settings, "LOTTO_DATABASE_URL", "postgresql+asyncpg://mystery_user:S3cr3tPw@127.0.0.1:5432/x_db")

    def boom(dsn):
        raise RuntimeError(f'missing "=" after "{dsn}" in connection info string')
    monkeypatch.setattr(db_source, "psycopg_query", boom)
    with pytest.raises(service.ServiceError) as exc:
        service.analyze_db("u1", {"game": "fun5", "draw_date": "2026-11-30"})
    assert exc.value.code == "DB_UNAVAILABLE" and "S3cr3tPw" not in exc.value.message
    assert "S3cr3tPw" not in caplog.text and "mystery_user:***@" in caplog.text
    assert service._hide_password("host=h password='a b' user=u") == "host=h password=*** user=u"
    assert service._hide_password("password=xyz dbname=d") == "password=*** dbname=d"
