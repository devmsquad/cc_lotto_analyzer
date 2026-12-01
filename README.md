# Draw Analyzer (FastAPI) — every draw game, file or database

Replaces the Django **Match5_9** analyzer and the **Power 7** GPU analyzer with one service.
For the chosen game it scores **every possible draw** against the tickets and lets you filter / sort all of them.

| game | numbers | all draws | tiers (`<tier>` below) |
|---|---|---|---|
| `fun5` | 5 digits 0-9 | 100,000 | `straight`, `rumble`, `chance_5` … `chance_1` |
| `lucky3` | 3 digits 0-9 | 1,000 | `straight`, `rumble`, `chance_3` … `chance_1` |
| `4ball` | 4 digits 0-9 | 10,000 | `straight`, `rumble`, `chance_4` … `chance_1` |
| `xtreme6` | 6 of 1..25 | 177,100 | `6`, `5`, `4`, `3` (numbers matched) |
| `power7` | 7 of 1..40 | 18,643,560 | `7`, `6`, `5`, `4`, `3` |

Rules (same as cc_lotto `run_game_analysis`, checked line-for-line, 0 differences):
* straight = same digits, same order · rumble = same digits, any order · chance_m = last *m* digits equal (only the longest counts)
* pool games: a line wins the tier = how many of its numbers are in the draw (3 or more)
* digit lines play straight / rumble / chance when that amount is > 0 (one line can play several); pool lines always play.

No GPU needed: winners are **counted** (histograms for digit games, subset counting for pool games),
so Power 7 with 1 lakh tickets takes seconds on the CPU, not every ticket × every draw.

## Run
```
pip install -r requirements.txt
cp .env.example .env            # set JWT_PUBLIC_KEY_PATH, and LOTTO_DATABASE_URL for the database source
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
```
Data per user lives under `ANALYZER_DATA_DIR/jobs/<user>/` (deleted after `ANALYZER_JOB_TTL_HOURS`).
Each analysis is written to its own `runs/<id>/` and then switched in atomically, so a user who uploads again
while another tab / worker is still reading never gets a broken answer: old or new result, or
`409 RESULTS_REPLACED` ("reload") in the rare case a request outlives two newer analyses. A failed upload keeps
the previous analysis. Disk per analysis: Power 7 ≈ 0.5 GB (all 18.6 M draws), xtreme6 ≈ 35 MB, fun5 ≈ 30 MB;
an old run is removed 5 minutes after it was replaced.

## Two sources

### 1. File — `POST /api/upload/` (multipart)
`customer_file` (.xlsx / .csv order export) + optional `game`, `budget`, `page`, payouts.
* Columns found by header (`Product Name`, `Straight Amount`, `Rumble Amount`, `Chance Amount`, `Coupons`, `Order ID`, …);
  files without those headers are read by position like the old analyzers.
* `game` optional: taken from the `Product Name` column. If the file has several games → `400 GAME_REQUIRED`, send `game`.
* Rows of other games are skipped (`metadata.other_products`); bad coupons are reported with row + reason
  (`metadata.invalid_rows`, `metadata.invalid_samples`), never silently used.
* Digit games also take bundle rows (product e.g. `LUCKY PACK`, another column `FUN 5`) — old Match5_9 rule.
* Coupons as cc_lotto: digit `1,2,3,4,5` or `12345` (one digit per part), pool `3,7,12,…` (trailing comma ok).
* The file is read once (game detection + parsing): 1 lakh-row .xlsx ≈ 10 s, .csv ≈ 1 s.

### 2. Database — `POST /api/analyze-db/` (JSON)
```json
{"game": "fun5", "draw_date": "2026-11-30", "budget": 100000}
{"game": "xtreme6", "start_datetime": "2026-11-29T21:00:00+04:00", "end_datetime": "2026-11-30T21:00:00+04:00"}
```
* Reads cc_lotto `number_game_DDMMYYYY` tables (read only). Cancelled lines (`is_active` false, `mode` cancelled/void/…) are left out, as cc_lotto does.
* `draw_date`: every line whose `draw_date` is that day (tables of D-1 and D; a row without `draw_date` counts for its table day — same fallback as cc_lotto).
* window: lines with `sold_at` in [start, end) — end not included; at most 62 days. Times without zone = Dubai.
* Games: `ANALYZER_DB_GAMES` (default fun5, lucky3, 4ball, xtreme6). **Power 7 is not in cc_lotto → file only.**
* Small transfer (1 Dec 2026): a database analysis reads only id-step + numbers + entry flags, packed into one value per table (~14 bytes a line instead of ~200: 54,000 lines = 0.76 MB instead of 9.7 MB). Ticket / POS / store of the lines are read when someone opens the winners of a draw or downloads them.
* Payouts: `GET /api/games/` and every analysis start from the payouts saved in cc_lotto (`game_settings.payout_config_by_game`, the same row cc_lotto reads); a payout sent in the request still wins. Read fresh on every request (a change is used at once). Not set / not reachable / not saved → built-in values (or the last good read).
* Winner rows carry `order_id` = ticket_id, `pos_no` = pos_id, merchant / supervisor / phone.

Both answer the same page (2000 rows, lowest payout first) and the same envelope:
`{success, message, code, status, data: {count, next, previous, results, metadata}, errors[]}`.

## Payouts
Generic: `payout_<tier>` (e.g. `payout_straight`, `payout_chance_3`, `payout_5`). Old names still work:
* Power 7 form: `payout_3` … `payout_7`
* Match5_9 / cc_lotto: `straight_5_payout`, `rumble_5_payout`, `chance_5_payout` … `chance_1_payout`
  (cc_lotto slots: `chance_5` = all digits, `chance_4` = one less …; for fun5 this is the same as the digit count)
* pool cc_lotto: `match_<m>_payout`
Defaults per game: `GET /api/games/`.

## Rows
Every row: `combo_str`, `game`, `counts{tier}`, `amounts{tier}`, `total_payout`, `total_winners`, `within_budget`;
plus the old shapes — pool: `match_counts`; digit: `straight_results`, `rumble_results`, `chance_results`
(`"5_count"`, `"5_count_amnt"`, …) as Match5_9.

## Filters — `POST /api/filter/` (JSON), then `GET /api/filter/?page=N`
* per tier: `filter_<tier>_type` = any | exactly | atleast | upto | range, with `_value` or `_min` / `_max`
* old Match5_9: `straight_5_type/_value`, `rumble_5_type/_value`, `chance_<m>_type/_value`
* total payout: `payout_filter_type` (or `total_payout_filter_type`) + `payout_value` / `payout_min` / `payout_max` (old names too)
* total winners: `winners_filter_type` (or `total_winners_filter_type`) + value / min / max
* digit games: `straight_payout_filter_type`, `rumble_payout_filter_type`, `chance_payout_filter_type` (+ `_value/_min/_max`)
* `within_budget_only`, `sort_order` asc | desc (equal payouts keep draw order)
* a filter on a tier the game does not have → 400 (never ignored)

## Winners / CSV
* `GET /api/winners/{combo}/{tier}/` — e.g. `/api/winners/1,2,3,4,5/straight/`, `/api/winners/3,8,11,20,24,25/4/`
* Match5_9 form: `/api/winners/{combo}/chance/3/`, `/straight/5/`; `/chance/` alone = every chance tier
* `GET /api/download/{combo}/{tier}/` (same forms), `GET /api/download-all/{combo}/` (highest prize first)

## Other
`GET /api/games/`, `GET /api/progress/?token=<jwt>` (SSE), `POST /api/session/clear/`, `GET /api/health/`, `GET /api/status/`.

## Differences from the old analyzers (on purpose)
* Every draw is listed, also draws nobody wins (payout 0 — usually the ones you look for). Old Match5_9 / cc_lotto
  listed only draws with a winner: filter `winners_filter_type=atleast`, `winners_value=1` gives that list.
* A payout of 0 still counts the winners of that tier (as cc_lotto). Old Match5_9 skipped the whole part
  (straight / rumble / chance) when its payout was 0, so its `total_winners` was lower in that case.
* Coupons `12345` without commas are used (cc_lotto does; old Match5_9 skipped them).

## Tests
```
pytest -q                     # engines vs rules written out per line, every game; filters; file + DB flows
ANALYZER_TEST_PG=<minipg.py> pytest -q tests/test_db_source.py   # also against a real Postgres
```
`tests/test_api.py` needs fastapi + httpx installed.
