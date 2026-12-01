"""Payouts come from cc_lotto's saved settings (game_settings.payout_config_by_game), 1 Dec 2026.

tests/cc_lotto_saved_payouts.json was made with cc_lotto's own code: "stored" is what cc_lotto saves after
an admin sets fun5 / lucky3 / 4ball / xtreme6 payouts, "public" is how cc_lotto itself reads them back
(per match). The analyzer must read the same numbers."""
import json
import os
import re
from datetime import datetime, timezone

import pytest

from app import db_source, service, settings
from app.games import GAMES, get_game

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "cc_lotto_saved_payouts.json")))
STORED, PUBLIC = FIX["stored"], FIX["public"]


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(settings, "WORKERS", 2)
    monkeypatch.setattr(settings, "LOTTO_DATABASE_URL", "postgresql://x@db/test")
    service._saved_cache.update(at=0.0, value=None)
    yield
    service._saved_cache.update(at=0.0, value=None)


def fake_db(cfg=STORED, with_column=True, rows=True, calls=None):
    def factory():
        def q(sql, params):
            if calls is not None:
                calls.append(sql)
            if "information_schema.columns" in sql:
                return ([{"column_name": c} for c in ("id", "payout_config_by_game", "updated_at")] if with_column
                        else [{"column_name": "id"}])
            if 'FROM "game_settings"' in sql:
                return [{"cfg": json.dumps(cfg), "updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)}] if rows else []
            raise AssertionError(sql)
        return q
    return factory


def tier_of_public(game, key):
    """cc_lotto public key -> analyzer tier"""
    g = get_game(game)
    m = re.fullmatch(r"(straight|rumble)_\d+_payout", key)
    if m:
        return m.group(1)
    n = int(re.fullmatch(r"(?:chance|match)_(\d+)_payout", key).group(1))
    return f"chance_{n}" if g.family == "digit" else str(n)


@pytest.mark.parametrize("game", ["fun5", "lucky3", "4ball", "xtreme6"])
def test_same_numbers_as_cc_lotto(game):
    saved = service.saved_payouts(fake_db())
    payouts, source = service.base_payouts(get_game(game), saved)
    expected = {tier_of_public(game, k): v for k, v in PUBLIC[game].items()}
    assert payouts == {t: float(expected[t]) for t in get_game(game).tiers}
    assert set(source.values()) == {"database"}


def test_values_set_by_the_admin():
    saved = service.saved_payouts(fake_db())
    assert service.base_payouts(get_game("fun5"), saved)[0] == {
        "straight": 45000, "rumble": 1100, "chance_5": 9000, "chance_4": 5000, "chance_3": 1250, "chance_2": 85, "chance_1": 12}
    assert service.base_payouts(get_game("lucky3"), saved)[0]["chance_3"] == 1300
    assert service.base_payouts(get_game("lucky3"), saved)[0]["chance_1"] == 11
    assert service.base_payouts(get_game("4ball"), saved)[0]["chance_2"] == 80
    assert service.base_payouts(get_game("xtreme6"), saved)[0] == {"6": 50000, "5": 3000, "4": 80, "3": 15}


def test_games_api_shows_database_payouts():
    saved = service.saved_payouts(fake_db())
    info = {g["game"]: g for g in service.games_info(saved)}
    assert info["fun5"]["default_payouts"]["straight"] == 45000 and info["fun5"]["payout_source"] == "database"
    assert info["fun5"]["code_default_payouts"]["straight"] == 40000
    assert info["power7"]["payout_source"] == "default"            # not a cc_lotto game
    assert info["power7"]["default_payouts"] == {t: float(v) for t, v in GAMES["power7"].default_payouts.items()}
    assert saved["loaded"] and saved["updated_at"].startswith("2026-12-01")


def test_partly_saved_and_bad_values_keep_defaults():
    saved = service.saved_payouts(fake_db({"fun5": {"straight_5_payout": 41000, "chance_2_payout": "x", "chance_1_payout": -5}}))
    payouts, source = service.base_payouts(get_game("fun5"), saved)
    assert payouts["straight"] == 41000 and source["straight"] == "database"
    assert payouts["chance_2"] == 85 and source["chance_2"] == "default"
    assert payouts["chance_1"] == 10 and source["chance_1"] == "default"
    assert service.base_payouts(get_game("lucky3"), saved)[1] == {t: "default" for t in get_game("lucky3").tiers}


@pytest.mark.parametrize("kw", [dict(with_column=False), dict(rows=False)])
def test_nothing_saved_yet(kw):
    saved = service.saved_payouts(fake_db(**kw))
    assert saved["payouts"] == {} and saved["error"] == "no payouts saved in cc_lotto yet"
    assert service.base_payouts(get_game("fun5"), saved)[0]["straight"] == 40000


def test_database_down_uses_defaults_or_last_good(monkeypatch):
    def broken():
        raise RuntimeError("connection refused to postgresql://u:SECRET@h/db")
    saved = service.saved_payouts(broken)
    assert not saved["loaded"] and "SECRET" not in saved["error"]
    assert service.base_payouts(get_game("fun5"), saved)[0]["straight"] == 40000
    good = service.saved_payouts(fake_db())
    assert good["loaded"]
    again = service.saved_payouts(broken)
    assert again["loaded"] and again["payouts"]["fun5"]["straight_5_payout"] == 45000 and "last read kept" in again["error"]


def test_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "LOTTO_DATABASE_URL", "")
    saved = service.saved_payouts()
    assert not saved["loaded"] and saved["payouts"] == {}


def test_no_cache_a_saved_change_is_used_at_once():
    calls = []
    first = service.saved_payouts(fake_db(calls=calls))
    changed = dict(STORED, fun5=dict(STORED["fun5"], straight_5_payout=46000))
    second = service.saved_payouts(fake_db(changed, calls=calls))
    assert len(calls) == 4                       # every call reads the database (2 queries each)
    assert first["payouts"]["fun5"]["straight_5_payout"] == 45000
    assert second["payouts"]["fun5"]["straight_5_payout"] == 46000
    assert service.base_payouts(get_game("fun5"), second)[0]["straight"] == 46000


def test_analysis_uses_saved_payouts_and_form_still_wins(monkeypatch):
    monkeypatch.setattr(service, "_default_query", fake_db())     # the analysis reads cc_lotto itself
    lines = "\n".join(f'{i},P1,T{i},FUN 5,S,L,0,B,0,1,0,Success,2026-11-30 10:00,"1,2,3,4,{i % 10}"' for i in range(1, 30))
    data = ("Sl.No,POS No.,Order ID,Product Name,Store Name,Seller Name,Seller Mobile,Bind With,Straight Amount,"
            "Rumble Amount,Chance Amount,Payment Status,Purchase Date,Coupons\n" + lines).encode()
    res = service.upload("u1", "f.csv", data, {"game": "fun5"})
    assert res["metadata"]["payouts"]["straight"] == 45000
    res = service.upload("u1", "f.csv", data, {"game": "fun5", "straight_5_payout": "40000", "payout_chance_1": "7"})
    assert res["metadata"]["payouts"]["straight"] == 40000 and res["metadata"]["payouts"]["chance_1"] == 7
    assert res["metadata"]["payouts"]["chance_5"] == 9000     # not sent -> saved value


def test_load_saved_payouts_sql_shape():
    seen = []

    def q(sql, params):
        seen.append(sql)
        if "information_schema" in sql:
            return [{"column_name": "payout_config_by_game"}, {"column_name": "id"}]
        return [{"cfg": json.dumps({"FUN5": STORED["fun5"], "bad": 3}), "updated_at": None}]
    out = db_source.load_saved_payouts(q)
    assert out["payouts"] == {"fun5": STORED["fun5"]} and out["updated_at"] is None
    assert 'ORDER BY "id" ASC LIMIT 1' in seen[1]          # the row cc_lotto itself reads


def test_real_postgres_game_settings():
    """cc_lotto's own CREATE TABLE "game_settings" (JSON column) in a real Postgres; skipped without one."""
    import importlib.util

    path = os.environ.get("ANALYZER_TEST_PG")
    if not path or not os.path.exists(path):
        pytest.skip("no test Postgres (ANALYZER_TEST_PG)")
    spec = importlib.util.spec_from_file_location("minipg", path)
    mp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mp)
    admin = mp.Conn("postgres")
    admin.query("DROP DATABASE IF EXISTS analyzer_settings_test")
    admin.query("CREATE DATABASE analyzer_settings_test")
    admin.close()
    c = mp.Conn("analyzer_settings_test")
    c.query('''CREATE TABLE "game_settings" ("id" BIGSERIAL PRIMARY KEY, "draw_time_hhmm" VARCHAR(5) NOT NULL DEFAULT '22:30',
        "jackpot_price" DOUBLE PRECISION NOT NULL DEFAULT 0, "jackpot_price_by_game" JSON NOT NULL DEFAULT '{}'::json,
        "payout_config_by_game" JSON NOT NULL DEFAULT '{}'::json, "updated_by" VARCHAR(64) NULL,
        "created_at" TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        "updated_at" TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    c.query(f"INSERT INTO game_settings (payout_config_by_game) VALUES ({mp.lit(json.dumps(STORED))}::json)")
    c.query("INSERT INTO game_settings (payout_config_by_game) VALUES ('{\"fun5\": {\"straight_5_payout\": 1}}'::json)")

    def factory():
        conn = mp.Conn("analyzer_settings_test")

        def run(sql, params):
            text = re.sub(r"%\((\w+)\)s", lambda m: mp.lit(params[m.group(1)]), sql)
            rows, _ = conn.query(text)
            return [dict(zip(r._names, r)) for r in rows]
        run.close = conn.close
        return run
    saved = service.saved_payouts(factory)
    assert saved["loaded"] and saved["payouts"] == STORED            # the first row, as cc_lotto reads it
    for game in ("fun5", "lucky3", "4ball", "xtreme6"):
        payouts, _ = service.base_payouts(get_game(game), saved)
        assert payouts == {tier_of_public(game, k): float(v) for k, v in PUBLIC[game].items()}
    c.close()
