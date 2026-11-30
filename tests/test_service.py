"""File upload / database -> pages -> filters -> winners -> CSV for every game, without HTTP,
checked against the pure-Python rules in tests/helpers.py."""
import csv
import json
import io
import random

import numpy as np
import pytest

from app import service, settings
from app.engine import engine_for, payout_vector
from app.games import GAMES, get_game
from tests.helpers import csv_bytes, lines_of, make_rows, reference_counts, reference_tiers, xlsx_bytes

FAST = ["lucky3", "4ball", "fun5", "xtreme6"]


@pytest.fixture(autouse=True)
def jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(settings, "WORKERS", 2)
    yield


def check_rows(name, rows_in, results, payouts):
    g = get_game(name)
    lines, flags = lines_of(name, rows_in)
    for row in results:
        draw = [int(x) for x in row["combo_str"].split(",")]
        ref = reference_counts(g, lines, flags, draw)
        assert [row["counts"][t] for t in g.tiers] == ref.tolist(), (name, draw)
        assert row["total_payout"] == pytest.approx(float(ref @ payout_vector(g, payouts)))
        assert row["total_winners"] == int(ref.sum())


@pytest.mark.parametrize("name", FAST)
def test_upload_every_game(name):
    rows = make_rows(name, 600, seed=3)
    res = service.upload("u1", "orders.csv", csv_bytes(rows), {}, page_size=500)
    e, g = engine_for(name), get_game(name)
    json.dumps(res)
    assert res["count"] == e.total_draws and res["metadata"]["game"] == name
    assert res["metadata"]["lines"] == 600 and res["metadata"]["invalid_rows"] == 0
    pays = [r["total_payout"] for r in res["results"]]
    assert pays == sorted(pays)
    check_rows(name, rows, res["results"][:40], g.default_payouts)
    # random later pages
    total_pages = res["total_pages"]
    for p in random.Random(1).sample(range(1, total_pages + 1), min(4, total_pages)):
        page = service.get_page("u1", p, 500)
        check_rows(name, rows, page["results"][:15], g.default_payouts)
    # old response shapes
    r0 = res["results"][0]
    if g.family == "pool":
        assert set(r0["match_counts"]) == set(g.tiers)
    else:
        assert f"{g.size}_count" in r0["straight_results"] and "1_count_amnt" in r0["chance_results"]


def test_xlsx_auto_game_and_payout_names():
    rows = make_rows("fun5", 300, seed=4)
    form = {"straight_5_payout": "100", "payout_chance_1": "1", "budget": "5000"}
    res = service.upload("u1", "orders.xlsx", xlsx_bytes(rows), form, page_size=300)
    assert res["metadata"]["game"] == "fun5"
    payouts = dict(get_game("fun5").default_payouts, straight=100, chance_1=1)
    assert res["metadata"]["payouts"] == {k: float(v) for k, v in payouts.items()}
    check_rows("fun5", rows, res["results"][:30], payouts)
    assert all(r["within_budget"] == (r["total_payout"] <= 5000) for r in res["results"])


def test_mixed_file_needs_game_and_reports_other_rows():
    rows = make_rows("fun5", 100, seed=5) + make_rows("lucky3", 50, seed=6)
    with pytest.raises(service.ServiceError) as exc:
        service.upload("u1", "mix.csv", csv_bytes(rows), {})
    assert exc.value.code == "GAME_REQUIRED"
    res = service.upload("u1", "mix.csv", csv_bytes(rows), {"game": "lucky3"})
    assert res["metadata"]["lines"] == 50 and res["metadata"]["other_products"] == {"FUN 5": 100}


def test_invalid_rows_reported():
    rows = make_rows("xtreme6", 50, seed=7)
    bad = [r[:] for r in rows[:5]]
    bad[0][13] = "1,2,3,4,5"            # 5 numbers
    bad[1][13] = "1,2,3,4,5,26"         # out of range
    bad[2][13] = "1,1,2,3,4,5"          # repeated
    bad[3][13] = "a,b,c,d,e,f"
    bad[4][13] = ""
    res = service.upload("u1", "x.csv", csv_bytes(rows + bad), {})
    assert res["metadata"]["lines"] == 50 and res["metadata"]["invalid_rows"] == 5
    reasons = [s["reason"] for s in res["metadata"]["invalid_samples"]]
    assert reasons == ["5 numbers, need 6", "numbers must be 1..25", "a number is repeated", "'a' is not a number",
                       "no numbers"]
    d = make_rows("fun5", 10, seed=8)
    d[0][8] = d[0][9] = d[0][10] = 0    # digit row with no amount
    res = service.upload("u1", "d.csv", csv_bytes(d), {})
    assert res["metadata"]["lines"] == 9 and res["metadata"]["invalid_rows"] == 1


@pytest.mark.parametrize("bad,code", [
    ({"budget": "0"}, "VALIDATION_ERROR"), ({"budget": "x"}, "VALIDATION_ERROR"),
    ({"payout_straight": "-1"}, "VALIDATION_ERROR"), ({"game": "chess"}, "VALIDATION_ERROR")])
def test_upload_validation(bad, code):
    with pytest.raises(service.ServiceError) as exc:
        service.upload("u1", "a.csv", csv_bytes(make_rows("fun5", 5)), bad)
    assert exc.value.code == code


def test_no_valid_lines_and_bad_file():
    with pytest.raises(service.ServiceError) as exc:
        service.upload("u1", "a.csv", csv_bytes(make_rows("fun5", 5)), {"game": "lucky3"})
    assert exc.value.code == "NO_VALID_COUPONS"
    with pytest.raises(service.ServiceError):
        service.upload("u1", "a.txt", b"x", {})
    with pytest.raises(service.ServiceError):
        service.upload("u1", "a.xlsx", b"not excel", {"game": "fun5"})


@pytest.mark.parametrize("name", ["fun5", "xtreme6"])
def test_filters_against_numpy(name):
    rows = make_rows(name, 500, seed=9)
    service.upload("u1", "o.csv", csv_bytes(rows), {}, page_size=1000)
    g, e = get_game(name), engine_for(name)
    counts = np.load(service.run_dir("u1") / "counts.npy")
    payout = counts @ payout_vector(g, g.default_payouts)
    tier = g.tiers[-1]
    body = {f"filter_{tier}_type": "atleast", f"filter_{tier}_value": 1, "payout_filter_type": "upto",
            "payout_value": float(np.median(payout)), "sort_order": "desc"}
    res = service.apply_filter("u1", body, page_size=1000)
    want = np.flatnonzero((counts[:, g.tiers.index(tier)] >= 1) & (payout <= np.median(payout)))
    assert res["count"] == len(want)
    got = [e.draw_index([int(x) for x in r["combo_str"].split(",")]) for r in res["results"]]
    assert set(got) <= set(want.tolist())
    pays = [r["total_payout"] for r in res["results"]]
    assert pays == sorted(pays, reverse=True)
    with pytest.raises(service.ServiceError) as exc:
        service.apply_filter("u1", {"filter_9_type": "exactly"})
    assert exc.value.code == "VALIDATION_ERROR"
    empty = service.apply_filter("u1", {"payout_filter_type": "exactly", "payout_value": 0.5})
    assert empty["count"] == 0 and empty["results"] == []


@pytest.mark.parametrize("name", FAST)
def test_winners_and_csv(name):
    g = get_game(name)
    rows = make_rows(name, 400, seed=10)
    service.upload("u1", "o.csv", csv_bytes(rows), {})
    lines, flags = lines_of(name, rows)
    draw = lines[3] if g.family == "digit" else sorted(lines[3])
    combo = ",".join(map(str, draw))
    expected = [(i, t) for i, (l, f) in enumerate(zip(lines, flags)) for t in g.tiers
                if t in reference_tiers(g, l, f, draw)]
    for t in g.tiers:
        w = service.winners("u1", combo, t)
        assert [x["order_id"] for x in w["winners"]] == [rows[i][2] for i, tt in expected if tt == t]
        assert all(x["payout"] == g.default_payouts[t] for x in w["winners"])
    if g.family == "digit":
        w1 = service.winners("u1", combo, "chance", "2")
        assert w1["winners"] == service.winners("u1", combo, "chance_2")["winners"]
        allc = service.winners("u1", combo, "chance")
        assert allc["total_winners"] == sum(1 for _, t in expected if t.startswith("chance"))
        with pytest.raises(service.ServiceError):
            service.winners("u1", combo, "straight", "2")
    with pytest.raises(service.ServiceError):
        service.winners("u1", combo, "9")
    with pytest.raises(service.ServiceError):
        service.winners("u1", "1,2", g.tiers[0])
    name_csv, text = service.all_winners_csv("u1", combo)
    data = list(csv.reader(io.StringIO(text)))
    assert data[0] == service.CSV_HEADER and len(data) - 1 == len(expected)
    amounts = [float(r[10]) for r in data[1:]]
    assert amounts == sorted(amounts, reverse=True)
    _, one = service.winners_csv("u1", combo, g.tiers[-1])
    assert len(list(csv.reader(io.StringIO(one)))) - 1 == sum(1 for _, t in expected if t == g.tiers[-1])


def test_users_are_separate_and_clear():
    service.upload("a", "o.csv", csv_bytes(make_rows("lucky3", 50)), {})
    service.upload("b", "o.csv", csv_bytes(make_rows("4ball", 50)), {})
    assert service.get_page("a", 1)["metadata"]["game"] == "lucky3"
    assert service.get_page("b", 1)["metadata"]["game"] == "4ball"
    service.clear("a")
    with pytest.raises(service.ServiceError) as exc:
        service.get_page("a", 1)
    assert exc.value.code == "PROCESSING_NOT_COMPLETE"
    with pytest.raises(service.ServiceError):
        service.get_page("b", 999)


def test_games_info():
    info = {g["game"]: g for g in service.games_info()}
    assert set(info) == set(GAMES) and info["power7"]["total_draws"] == 18_643_560


@pytest.mark.slow
def test_power7_upload():
    rows = make_rows("power7", 300, seed=11)
    res = service.upload("u1", "p7.csv", csv_bytes(rows), {"payout_3": "25"}, page_size=200)
    assert res["count"] == 18_643_560 and res["metadata"]["payouts"]["3"] == 25.0
    payouts = dict(get_game("power7").default_payouts, **{"3": 25})
    check_rows("power7", rows, res["results"][:20], payouts)
    last = service.get_page("u1", res["total_pages"], 200)
    check_rows("power7", rows, last["results"][-20:], payouts)
    lines, _ = lines_of("power7", rows)
    combo = ",".join(map(str, sorted(lines[0])))
    assert service.winners("u1", combo, "7")["total_winners"] >= 1


def test_regression_rules_old_match5_9_and_cc_lotto():
    """found by the regression run against the old Django Match5_9 and cc_lotto"""
    from app import parsing
    rows = make_rows("fun5", 6, seed=12)
    rows[0][3], rows[0][7] = "LUCKY PACK", "FUN 5"      # bundle row bound to FUN 5 -> counted (old Match5_9)
    rows[1][3], rows[1][7] = "LUCKY PACK", "FUN 6"      # bound to another game -> not counted
    rows[2][13] = "12345"                               # no commas -> counted (cc_lotto)
    rows[3][13] = "01,2,3,4,5"                          # two characters -> not a digit (cc_lotto / old)
    rows[4][3] = "XTREME 6"                             # another game -> skipped even if a cell says FUN 5
    rows[4][7] = "FUN 5"
    lines = parsing.parse_file(get_game("fun5"), "a.csv", csv_bytes(rows))
    assert [d["order_id"] for d in lines.details] == [rows[0][2], rows[2][2], rows[5][2]]
    assert lines.invalid_samples[0]["reason"] == "digits must be 0-9"
    assert lines.other_products == {"LUCKY PACK": 1, "XTREME 6": 1}
    x = make_rows("xtreme6", 2, seed=13)
    x[0][13] = x[0][13] + ","                           # trailing comma -> ignored (cc_lotto)
    x[1][3], x[1][7] = "LUCKY PACK", "XTREME 6"         # bundles only for digit games (old Power 7 rule)
    lines = parsing.parse_file(get_game("xtreme6"), "a.csv", csv_bytes(x))
    assert len(lines.details) == 1


def test_failed_upload_keeps_previous_and_rerun_replaces():
    service.upload("u1", "o.csv", csv_bytes(make_rows("lucky3", 50)), {})
    first = service.run_dir("u1")
    with pytest.raises(service.ServiceError):
        service.upload("u1", "o.csv", csv_bytes(make_rows("lucky3", 5)), {"game": "fun5"})   # no fun5 lines
    assert service.run_dir("u1") == first and service.get_page("u1", 1)["metadata"]["game"] == "lucky3"
    service.upload("u1", "o.csv", csv_bytes(make_rows("4ball", 50)), {})
    assert service.run_dir("u1") != first and first.exists()          # old run kept a while for readers
    assert service.get_page("u1", 1)["metadata"]["game"] == "4ball"
    service.apply_filter("u1", {"filter_straight_type": "atleast", "filter_straight_value": 1})
    service.apply_filter("u1", {})
    assert service.get_page("u1", 1)["count"] == 10_000
    service.clear("u1")
    with pytest.raises(service.ServiceError) as exc:
        service.winners("u1", "1,2,3,4", "straight")
    assert exc.value.code == "PROCESSING_NOT_COMPLETE"


def test_counts_stored_small():
    service.upload("u1", "o.csv", csv_bytes(make_rows("fun5", 200)), {})
    assert np.load(service.run_dir("u1") / "counts.npy").dtype == np.uint16
    assert np.load(service.run_dir("u1") / "winners.npy").dtype == np.int32


def test_games_info_payout_fields_unique():
    for g in service.games_info():
        assert len(g["payout_fields"]) == len(set(g["payout_fields"])), g["game"]
        assert g["payout_fields"][:len(g["tiers"])] == [f"payout_{t}" for t in g["tiers"]]
