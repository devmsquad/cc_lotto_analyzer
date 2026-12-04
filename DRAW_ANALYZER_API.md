# Draw Analyzer API – Frontend

Nov 30, 2026 · FastAPI service, replaces the Django Match5_9 analyzer and the Power 7 GPU analyzer.

One service for every draw game. For the chosen game it scores **every possible draw** against the tickets
and lets the user filter / sort all of them, then see or download the winners of one draw.

| game | numbers | all draws | tiers (used in filters, payouts, winners) |
|---|---|---|---|
| `fun5` | 5 digits 0-9 | 100,000 | `straight`, `rumble`, `chance_5` … `chance_1` |
| `lucky3` | 3 digits 0-9 | 1,000 | `straight`, `rumble`, `chance_3` … `chance_1` |
| `4ball` | 4 digits 0-9 | 10,000 | `straight`, `rumble`, `chance_4` … `chance_1` |
| `xtreme6` | 6 of 1..25 | 177,100 | `6`, `5`, `4`, `3` (numbers matched) |
| `power7` | 7 of 1..40 | 18,643,560 | `7`, `6`, `5`, `4`, `3` |

Get this list (with default payouts and labels) from `GET /api/games/` instead of hard-coding it.

## Contents

1. [Basics](#basics) · 2. [Flow](#flow) · 3. [Games](#1-games) · 4. [Upload a file](#2-analyse-a-file) ·
5. [Analyse from the database](#3-analyse-from-the-database) · 6. [Progress (SSE)](#4-progress-sse) ·
7. [Filter](#5-filter) · 8. [Pages](#6-pages) · 9. [Winners](#7-winners-of-one-draw) ·
10. [CSV downloads](#8-csv-downloads) · 11. [Clear](#9-clear) · 12. [Health](#10-health-no-token) ·
13. [Row shape](#row-shape) · 14. [Error codes](#error-codes)

---

## Basics

| Item | Value |
|---|---|
| Base URL | the analyzer server, e.g. `https://<analyzer-host>` |
| Auth | `Authorization: Bearer <JWT>` (same login token as before, RS256). Health endpoints need none. |
| SSE auth | `EventSource` cannot send headers → `/api/progress/?token=<JWT>` |
| Your data | one analysis per user (the token's `sub`), kept on the server ~24 h; a new analysis replaces it |
| Page size | 2000 rows |
| Amounts | AED (numbers) |

**Every JSON answer has the same envelope:**

```json
{
  "success": true,
  "message": "Filtered results retrieved successfully",
  "code": "FILTER_SUCCESS",
  "status": 200,
  "data": { },
  "errors": []
}
```

On an error: `success: false`, `data: null`, `code` = what went wrong ([table](#error-codes)), `errors` = list of
`{"field", "message"}` for form fields (may be empty). Show `message`; mark the inputs named in `errors[].field`.

---

## Flow

1. `GET /api/games/` → game list, tiers, default payouts.
2. Start an analysis: **file** `POST /api/upload/` **or** **database** `POST /api/analyze-db/`.
   Optional: open `GET /api/progress/?token=…` (SSE) at the same time for a progress bar (Power 7 takes ~40 s with 1 lakh lines).
3. The answer already holds page 1 (lowest payout first) and `data.next`.
   **If the analysis takes longer than ~25 s** (big day, busy server) the answer is **`202 PROCESSING_STARTED`**
   right away (no results yet) and the analysis goes on. Then follow the progress (SSE `/api/progress/?token=…`
   or poll `GET /api/analysis-status/` every 2-3 s) and when `status` is `completed` load the result with
   **`GET /api/filter/?page=1`**. On `error` show `progress.message`. (Cloudflare closes any request after
   100 s with error 524, so never wait on the POST for long.)
4. `POST /api/filter/` with the filter form → page 1 of the filtered draws.
5. `GET /api/filter/?page=N` → other pages of the **current** filter (or of all draws when no filter was sent).
6. Click a draw → `GET /api/winners/{combo}/{tier}/`, or download `GET /api/download-all/{combo}/`.

---

## 1. Games

`GET /api/games/`

Response `200` (two of the five games shown):

```json
{
  "success": true, "message": "Games", "code": "GAMES", "status": 200, "errors": [],
  "data": {
    "games": [
      {
        "game": "fun5", "title": "FUN 5", "family": "digit", "numbers_per_line": 5, "numbers": "digits 0-9",
        "total_draws": 100000,
        "tiers": ["straight", "rumble", "chance_5", "chance_4", "chance_3", "chance_2", "chance_1"],
        "tier_labels": {"straight": "5 Match", "rumble": "5 Match Rumble", "chance_5": "5 Match", "chance_4": "4 Match",
                        "chance_3": "3 Match", "chance_2": "2 Match", "chance_1": "1 Match"},
        "default_payouts": {"straight": 45000, "rumble": 1100, "chance_5": 9000, "chance_4": 5000,
                            "chance_3": 1250, "chance_2": 85, "chance_1": 12},
        "payout_source": "database",
        "payout_sources": {"straight": "database", "rumble": "database", "chance_5": "database", "…": "…"},
        "code_default_payouts": {"straight": 40000, "rumble": 1000, "chance_5": 8000, "chance_4": 5000,
                                 "chance_3": 1250, "chance_2": 85, "chance_1": 10},
        "payout_fields": ["payout_straight", "payout_rumble", "payout_chance_5", "…", "straight_5_payout", "…"],
        "products": ["FUN 5", "FUN5", "MATCH5 9", "MATCH 5 9"]
      },
      {
        "game": "xtreme6", "title": "XTREME 6", "family": "pool", "numbers_per_line": 6, "numbers": "1..25, all different",
        "total_draws": 177100,
        "tiers": ["6", "5", "4", "3"],
        "tier_labels": {"6": "6 Match Prize", "5": "5 Match Prize", "4": "4 Match Prize", "3": "3 Match Prize"},
        "default_payouts": {"6": 50000, "5": 3000, "4": 80, "3": 15},
        "payout_source": "database",
        "payout_sources": {"6": "database", "5": "database", "4": "database", "3": "database"},
        "code_default_payouts": {"6": 35000, "5": 2500, "4": 80, "3": 10},
        "payout_fields": ["payout_6", "payout_5", "payout_4", "payout_3", "…"],
        "products": ["XTREME 6", "XTREME6", "EXTREME 6", "EXTREME6"]
      }
    ],
    "database_games": ["fun5", "lucky3", "4ball", "xtreme6"],
    "database_configured": true,
    "saved_payouts": {"loaded": true, "updated_at": "2026-12-01T09:00:00+00:00", "error": null}
  }
}
```

- **`default_payouts` = the payouts saved in cc_lotto** (admin payout settings, `game_settings`), per game.
  Show these in the payout fields. An analysis that does not send a payout uses this value; a payout the
  form sends still wins. Read from cc_lotto on every request, so a saved change shows at once.
- `payout_source`: `database` (at least one payout from cc_lotto) or `default` (none saved, Power 7, or the
  database not set / not reachable). `payout_sources`: the same per tier. `code_default_payouts`: built-in values.
- `saved_payouts.loaded: false` + `error`: cc_lotto could not be read; the built-in values are shown.

- `family`: `digit` (fun5, lucky3, 4ball) or `pool` (xtreme6, power7) — the [row shape](#row-shape) differs.
- `database_games`: games that `POST /api/analyze-db/` accepts (**Power 7 is not in the lotto database → file only**).
- `database_configured: false` → hide the "from database" option.

---

## 2. Analyse a file

`POST /api/upload/` — `multipart/form-data`

| Field | Required | Meaning |
|---|---|---|
| `customer_file` | yes | `.xlsx` or `.csv` order export, max 200 MB |
| `game` | no* | `fun5` \| `lucky3` \| `4ball` \| `xtreme6` \| `power7`. *Needed when the file holds several games |
| `budget` | no | AED > 0, default 10,000,000; rows get `within_budget` |
| `payout_<tier>` | no | payout per winning line, e.g. `payout_straight`, `payout_chance_3`, `payout_5`. Missing = default |
| old payout names | no | still accepted: Match5_9 `straight_5_payout`, `rumble_5_payout`, `chance_5_payout`…; Power 7 `payout_3`…`payout_7` |
| `page` | no | page of the first answer, default 1 |

File columns are found by header (`Product Name`, `Straight Amount`, `Rumble Amount`, `Chance Amount`,
`Coupons` or `Numbers`, `Order ID`, `POS No.`, `Store Name`, `Seller Name`, `Seller Mobile`); old files without
these headers are read by position as before. Rows of other games are skipped and counted.

```
POST /api/upload/
Authorization: Bearer <JWT>
Content-Type: multipart/form-data

customer_file=@orders.csv
game=fun5
budget=100000
```

Response `200` (`results` cut to one row):

```json
{
  "success": true,
  "message": "File uploaded and processing completed successfully - all combinations available for filtering",
  "code": "PROCESSING_COMPLETE",
  "status": 200,
  "errors": [],
  "data": {
    "count": 100000,
    "next": "https://<analyzer-host>/api/filter/?page=2",
    "previous": null,
    "results": [ { "combo_str": "0,0,2,8,9", "game": "fun5", "total_payout": 1740.0, "total_winners": 129, "…": "see Row shape" } ],
    "metadata": {
      "game": "fun5",
      "source": {"type": "file", "filename": "orders.csv"},
      "processing_time": 0.06,
      "total_combinations": 100000,
      "original_count": 100000,
      "total_sales": 9990.0,
      "payouts": {"straight": 40000.0, "rumble": 1000.0, "chance_5": 8000.0, "chance_4": 5000.0,
                  "chance_3": 1250.0, "chance_2": 85.0, "chance_1": 10.0},
      "budget": 100000.0,
      "sort_order": "asc",
      "lines": 1998,
      "tickets": 1998,
      "rows_read": 2003,
      "game_rows": 2000,
      "invalid_rows": 2,
      "invalid_samples": [
        {"row": 5, "order_id": "ORD000003", "coupons": "1,2,3", "reason": "3 numbers, need 5"},
        {"row": 9, "order_id": "ORD000007", "coupons": "1,4,5,4,7", "reason": "no straight / rumble / chance amount"}
      ],
      "other_products": {"LUCKY 3": 3},
      "tables_read": [],
      "draws_without_winner": 0,
      "current_page": 1,
      "total_pages": 50,
      "page_size": 2000,
      "processing_type": "CPU (counting)", "processing_method": "CPU", "cuda_accelerated": false,
      "filter_time": 0, "storage_type": "disk", "filtering_method": "vectorized (all draws)"
    },
    "progress": {"status": "completed", "percentage": 100.0, "message": "Processing completed in 0.06 seconds",
                 "total_combinations": 100000, "processed_combinations": 100000, "current_batch": 1, "total_batches": 1,
                 "timestamp": 1796043399.30}
  }
}
```

`total_sales` (4 Dec 2026): sales in AED of the analysed game. File: sum of the Straight / Rumble / Chance amounts of the analysed rows. Database: `entry_price_aed` of every not-cancelled line of the game in the chosen draw date / time window (lines without a price count `ANALYZER_DEFAULT_ENTRY_PRICE`, default 5). It is also in the metadata of `GET /api/filter/` and `POST /api/filter/` (it does not change with a filter).


Show to the user: `lines` analysed, `invalid_rows` + `invalid_samples` (row number + reason, max 50 listed),
`other_products` (rows of other games that were skipped).

Errors here: `GAME_REQUIRED`, `VALIDATION_ERROR` (`customer_file`, `budget`, `payout_*`, `game`), `INVALID_SOURCE`
(file cannot be read), `NO_VALID_COUPONS`, `INVALID_CONTENT_TYPE`. Example — file with two games, no `game`:

```json
{
  "success": false,
  "message": "The file has several games; send `game` = one of: fun5 (2000 rows), lucky3 (3 rows)",
  "code": "GAME_REQUIRED", "status": 400, "data": null,
  "errors": [{"field": "game", "message": "required for this file"}]
}
```

---

## 3. Analyse from the database

`POST /api/analyze-db/` — JSON. Reads the tickets straight from the lotto (cc_lotto) database; cancelled tickets are left out.

| Field | Required | Meaning |
|---|---|---|
| `game` | yes | one of `database_games` (fun5, lucky3, 4ball, xtreme6) |
| `draw_date` | one of the two | `YYYY-MM-DD`: every ticket for that draw |
| `start_datetime` + `end_datetime` | one of the two | ISO date-time; tickets sold in [start, end) (end not included), max 62 days. No zone = Dubai |
| `budget`, `payout_<tier>`, old payout names, `page` | no | as in upload |

By draw:

```json
{"game": "xtreme6", "draw_date": "2026-11-30", "budget": 50000}
```

By sale time:

```json
{"game": "fun5", "start_datetime": "2026-11-29T21:00:00+04:00", "end_datetime": "2026-11-30T21:00:00+04:00"}
```

Response `200`: same as upload, with `"message": "Database tickets analysed - all combinations available for filtering"` and:

```json
"source": {"type": "database", "draw_date": "2026-11-30", "start_datetime": null, "end_datetime": null},
"tables_read": ["number_game_29112026", "number_game_30112026"]
```

Errors: `VALIDATION_ERROR` (`game` not in the database e.g. power7, no / bad date), `NO_VALID_COUPONS`
(no tickets for that choice), `INVALID_SOURCE` (bad range, more than 62 days), `DB_NOT_CONFIGURED` 503,
`DB_UNAVAILABLE` 503.

```json
{
  "success": false, "message": "Validation failed", "code": "VALIDATION_ERROR", "status": 400, "data": null,
  "errors": [{"field": "game", "message": "POWER 7 is not in the lotto database; upload a file. Database games: fun5, lucky3, 4ball, xtreme6"}]
}
```

### 202 – still running (upload and analyze-db)

```json
{"success": true, "message": "Analysis is running. Follow /api/progress/ (or /api/analysis-status/) and read the result with GET /api/filter/?page=1 when status is completed.",
 "code": "PROCESSING_STARTED", "status": 202,
 "data": {"progress": {"status": "processing", "percentage": 35.0, "message": "Processed …"},
          "progress_url": "/api/progress/?token=<token>", "status_url": "/api/analysis-status/", "result_url": "/api/filter/?page=1"},
 "errors": []}
```

```js
const r = await fetch(`${BASE}/api/analyze-db/`, {method: "POST", headers, body});
let res = await r.json();
if (res.code === "PROCESSING_STARTED") {
  for (;;) {
    await new Promise(ok => setTimeout(ok, 2500));
    const st = (await (await fetch(`${BASE}/api/analysis-status/`, {headers})).json()).data;
    setProgress(st.progress.percentage);
    if (st.failed) throw new Error(st.error);
    if (st.result_ready) { res = await (await fetch(`${BASE}/api/filter/?page=1`, {headers})).json(); break; }
  }
}
// res.data = page 1 as usual
```

`GET /api/analysis-status/` (token) →
`{"data": {"progress": {…same as SSE…}, "result_ready": true|false, "failed": true|false, "error": null|"…"}, "code": "ANALYSIS_STATUS"}`

---

## 4. Progress (SSE)

`GET /api/progress/?token=<JWT>` or `GET /api/progress/{sleep_time}/?token=<JWT>` (`sleep_time` 1-60 s, default 1).
`text/event-stream`; one event when something changes; the stream ends at `completed` or `error`.

```
data: {"percentage": 42.9, "message": "Processed 8,000,000 of 18,643,560 combinations", "status": "processing", "current_batch": 20, "total_batches": 47, "processed_combinations": 8000000, "timestamp": 1796043399.3, "sleep_time": 1}
```

`status`: `idle` · `queued` (another analysis is running) · `starting` · `processing` · `completed` · `error` (`message` says why).

```js
const es = new EventSource(`${BASE}/api/progress/?token=${jwt}`);
es.onmessage = (e) => { const p = JSON.parse(e.data); setProgress(p.percentage); if (["completed", "error"].includes(p.status)) es.close(); };
```

---

## 5. Filter

`POST /api/filter/` — JSON (sent as `text/plain` JSON also works, as before). Every field is optional; an
empty body `{}` = all draws again. Applies to **all** draws of the current analysis and returns page 1.

**Per tier** (`<tier>` from `GET /api/games/`, e.g. `straight`, `chance_3`, `5`):

| Field | Values |
|---|---|
| `filter_<tier>_type` | `any` (default) \| `exactly` \| `atleast` \| `upto` \| `range` — number of winning lines in that tier |
| `filter_<tier>_value` | integer ≥ 0 (for exactly / atleast / upto) |
| `filter_<tier>_min`, `filter_<tier>_max` | integers ≥ 0 (for range) |

Old names still work: Match5_9 `straight_5_type/_value`, `rumble_5_type/_value`, `chance_<m>_type/_value`
(no range); Power 7 `filter_3_type` … `filter_7_type`.

**Totals and others:**

| Field | Values |
|---|---|
| `payout_filter_type` (old: `total_payout_filter_type`) | same 5 types, on the draw's total payout |
| `payout_value`, `payout_min`, `payout_max` (old: `payout_filter_value/_min/_max`, `total_payout_filter_*`) | number ≥ 0 |
| `winners_filter_type` (old: `total_winners_filter_type`) | same 5 types, on total winning lines |
| `winners_value`, `winners_min`, `winners_max` (old: `winners_filter_*`, `total_winners_filter_*`) | integer ≥ 0 |
| `straight_payout_filter_type`, `rumble_payout_filter_type`, `chance_payout_filter_type` (digit games) | same 5 types, on that part's payout; values `<part>_payout_value/_min/_max` |
| `within_budget_only` | `true` = only draws with total payout ≤ budget |
| `sort_order` | `asc` (default, cheapest first) \| `desc`; equal payouts keep draw order |

A missing value counts as 0. A filter on a tier the game does not have → 400 (never silently ignored).

```json
{"filter_straight_type": "atleast", "filter_straight_value": 1,
 "payout_filter_type": "upto", "payout_value": 60000, "sort_order": "desc"}
```

Response `200` — same `data` as upload (`count`, `next`, `previous`, `results`, `metadata`), `code` `FILTER_SUCCESS`, plus:

```json
"metadata": { "total_combinations": 974, "original_count": 100000, "sort_order": "desc", "filter_time": 0.0018,
              "active_filters": [["straight", "atleast"], ["payout", "upto"]], "current_page": 1, "total_pages": 1, "page_size": 974 }
```

Tip: "only draws somebody wins" (the old Match5_9 list) = `{"winners_filter_type": "atleast", "winners_value": 1}`.

Error example:

```json
{
  "success": false, "message": "Validation failed", "code": "VALIDATION_ERROR", "status": 400, "data": null,
  "errors": [
    {"field": "filter_straight_type", "message": "\"between\" is not a valid choice."},
    {"field": "filter_7_type", "message": "FUN 5 has no tier '7'. Tiers: straight, rumble, chance_5, chance_4, chance_3, chance_2, chance_1"}
  ]
}
```

---

## 6. Pages

`GET /api/filter/?page=N[&page_size=M]` — page N of the current filter (all draws if no filter was sent).
`page_size` default 2000, max 5000. Same `data` shape as filter. Use `data.next` / `data.previous` as given.

A page past the end → `404 PAGE_NOT_FOUND`. No analysis yet (or cleared / expired) → `400 PROCESSING_NOT_COMPLETE`.

---

## 7. Winners of one draw

`GET /api/winners/{combo}/{tier}/` · Match5_9 form `GET /api/winners/{combo}/{part}/{match}/`

- `combo` = the draw as in `combo_str`: digit games `1,0,2,6,8` (or `10268`); pool games `5,6,7,15,20,24`.
- `tier`: any tier of the game; digit games also `chance` = every chance tier.
- Match5_9 form: `/straight/5/`, `/rumble/5/`, `/chance/3/` (= `chance_3`).

```
GET /api/winners/1,0,2,6,8/straight/
GET /api/winners/1,0,2,6,8/chance/1/
GET /api/winners/1,2,3,4,5,6/4/          (xtreme6)
```

Response `200` (`winners` cut to one):

```json
{
  "success": true, "message": "Found 119 winners (chance_1)", "code": "WINNERS_FOUND", "status": 200, "errors": [],
  "data": {
    "winners": [
      {"sl_no": 1, "pos_no": "1011", "order_id": "ORD000048", "product_name": "FUN 5", "store_name": "Store 4",
       "seller_name": "Seller 9", "seller_mobile": "500000048", "numbers": "8,2,6,9,8",
       "game_type": "chance", "match_type": "1 Match", "tier": "chance_1", "matches": 1, "payout": 10.0,
       "matching_numbers": "8"}
    ],
    "game": "fun5", "game_type": "chance", "match_type": "chance_1", "combination": "1,0,2,6,8", "total_winners": 119
  }
}
```

Pool game item: `"game_type": "match"`, `"match_type": "4 Match Prize"`, `"tier": "4"`, `"matches": 4`,
`"matching_numbers": "2,3,4,5"`; and top-level `"match_type": 4` (a **number** for pool games, as the old Power 7 API).
Database analysis: `order_id` = ticket id, `pos_no` = POS id, `store_name` = merchant, `seller_name` = supervisor.

Errors: `INVALID_MATCH_TYPE` (tier not in this game), `INVALID_COMBINATION` (e.g. `"FUN 5: the combination must be 5 digits 0-9, e.g. 1,2,3,4,5"`), `PROCESSING_NOT_COMPLETE`.

---

## 8. CSV downloads

| Request | File |
|---|---|
| `GET /api/download/{combo}/{tier}/` (and `/{part}/{match}/`) | winners of one tier: `winners_straight_matches_1,0,2,6,8.csv` |
| `GET /api/download-all/{combo}/` | every winner of the draw, highest prize first: `all_winners_1,0,2,6,8.csv` |

`Content-Type: text/csv`, `Content-Disposition: attachment; filename="…"`. Send the `Authorization` header
(fetch + blob download, not a plain link). One row per winning part, so a ticket that won straight and chance has two rows.

```
Sl.No,TICKET ID,SELLER FIRST NAME,SELLER LAST NAME,SELLER MOBILE,COUPONS,STRAIGHT AMOUNT,RUMBLE AMOUNT,CHANCE AMOUNT,WINNER TYPE,WINNING AMOUNT,MATCHING NUMBER
1,ORD000977,Store 9,Seller 2,500000977,"1,0,2,6,8",5,0,5,5 Match,40000.0,"1,0,2,6,8"
```

Errors come as the JSON envelope (same codes as winners).

---

## 9. Clear

`POST /api/session/clear/` — deletes the user's analysis.

```json
{"success": true, "message": "Session cleared successfully", "code": "SESSION_CLEARED", "status": 200,
 "data": {"session_keys_cleared": ["current.json", "progress.json", "runs"], "session_flushed": true}, "errors": []}
```

`POST /api/sessions/clear-all/` → `{"sessions_cleared": 5}`, code `ALL_SESSIONS_CLEARED`. It deletes **every user's**
analysis: admin use only, do not put it on a normal screen.

---

## 10. Health (no token)

| Request | Answer |
|---|---|
| `GET /api/live/` | `200`, code `LIVE` |
| `GET /api/health/` (= `/api/ready/`) | `200 HEALTHY` / `503 UNHEALTHY`; `data`: `status`, `storage_writable`, `games` (draws per game), `database_configured`, `auth` |
| `GET /api/status/` (= `/api/health/database/`) | `cpu_count`, `workers`, `memory_available_gb`, `disk_free_gb`, `processing`, `games` |

---

## Row shape

Every row of `results`:

| Field | Meaning |
|---|---|
| `combo_str` | the draw, e.g. `"1,0,2,6,8"` / `"5,6,7,15,20,24"` |
| `game` | game |
| `total_payout` | AED paid if this draw comes |
| `total_winners` | winning lines |
| `within_budget` | `total_payout` ≤ budget |
| `counts` | `{tier: winning lines}` — all games |
| `amounts` | `{tier: AED}` — all games |

Plus, for the old screens:

**Digit games** (as Match5_9; `N` = 5 / 3 / 4):

```json
"straight_results": {"5_count": 1, "5_count_amnt": 40000.0},
"rumble_results":   {"5_count": 1, "5_count_amnt": 1000.0},
"chance_results":   {"5_count": 1, "5_count_amnt": 8000.0, "4_count": 1, "4_count_amnt": 5000.0,
                     "3_count": 3, "3_count_amnt": 3750.0, "2_count": 11, "2_count_amnt": 935.0,
                     "1_count": 119, "1_count_amnt": 1190.0}
```

**Pool games** (as Power 7):

```json
"match_counts": {"6": 0, "5": 0, "4": 0, "3": 2}
```

Draws that nobody wins are listed too (payout 0). Rules: straight = same digits same order · rumble = same
digits any order · chance_m = the last m digits equal (only the longest counts) · pool = how many numbers match (3+).

---

## Error codes

| HTTP | `code` | When |
|---|---|---|
| 202 | `PROCESSING_STARTED` | upload / analyze-db still running after ~25 s — follow progress, then `GET /api/filter/?page=1` |
| 400 | `VALIDATION_ERROR` | a field is wrong — see `errors[].field` |
| 400 | `GAME_REQUIRED` | the file has several games; send `game` |
| 400 | `NO_VALID_COUPONS` | no usable lines (file / date); `errors` may list rows |
| 400 | `INVALID_SOURCE` | file cannot be read, or bad database range |
| 400 | `INVALID_JSON` | body is not JSON |
| 400 | `INVALID_CONTENT_TYPE` | upload not multipart, or a file sent to `/api/filter/` |
| 400 | `PROCESSING_NOT_COMPLETE` | no analysis for this user (not run, cleared, or expired) |
| 400 | `INVALID_MATCH_TYPE` | winners / download: tier not in this game |
| 400 | `INVALID_COMBINATION` | winners / download: draw written wrong |
| 401 | `NOT_AUTHENTICATED` | no / expired / invalid token (`message` says which) |
| 404 | `PAGE_NOT_FOUND` | page past the end |
| 404 | `NOT_FOUND` | unknown URL |
| 409 | `RESULTS_REPLACED` | the same user started a new analysis while this request was reading — reload |
| 500 | `SERVER_ERROR` | unexpected; try again |
| 503 | `DB_NOT_CONFIGURED` | database source not set up on the server |
| 503 | `DB_UNAVAILABLE` | cannot connect to the lotto database (also on winners / downloads of a database analysis: ticket details are read from the database when a draw is opened) |
| 503 | `UNHEALTHY` | health: storage not writable |

**Behaviour notes**

- Analyses run one at a time on the server; others wait (`status: "queued"` in progress). A request waits at most
  ~25 s (`ANALYZER_SYNC_WAIT_SECONDS`) and then answers `202 PROCESSING_STARTED`; the analysis goes on.
- A failed new analysis keeps the user's previous one.
- Power 7 with 1 lakh lines: ~40 s (CSV), ~50 s (xlsx): such uploads now answer 202 and finish in the background.
