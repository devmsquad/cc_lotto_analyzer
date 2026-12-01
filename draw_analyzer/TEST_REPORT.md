# Draw Analyzer — regression & load test (2026-11-30)

Machine: 2 CPU cores, 7 GB RAM (production with more cores is faster on Power 7).

## Regression (old code run side by side)
| against | data | result |
|---|---|---|
| old Django Match5_9 (its own row parsing + `processing.py`) | the two sample files, .xlsx and .csv | lines + play flags identical; every compared draw: counts, payout, winners identical (0 mismatches) |
| old Power 7 FastAPI (verified earlier against the GPU version) | real `POWER 7 18.10.2025.xlsx` (50k lines) + 1 lakh lines | all 18,643,560 draws: counts, payout and sort order identical |
| cc_lotto `run_game_analysis` | lucky3 30k, 4ball 40k, fun5 50k, xtreme6 20k tickets, custom payouts incl. aliases | every draw identical (0 mismatches); 1600 random payout-field combinations map like cc_lotto |

Found and fixed by the regression:
* bundle rows (`LUCKY PACK` + `FUN 5` in another column) were skipped — old Match5_9 counts them (118 rows in the sample)
* `01,2,3,4,5` was accepted — cc_lotto / old reject a part with two characters
* cc_lotto payout aliases `match_6_payout … match_2_payout` were ignored for digit games (4ball totals wrong)

## Load
| test | result |
|---|---|
| 1 lakh lines .csv: lucky3 / 4ball / fun5 / xtreme6 / power7 | 1.2 s / 1.4 s / 1.5 s / 1.8 s / 39 s |
| 1 lakh lines .xlsx: fun5 / power7 | 9 s / 49 s (was 19 s / 57 s: file now read once) |
| cc_lotto DB: fun5 1 lakh lines / xtreme6 48k | 2.2 s / 1.5 s |
| page / filter / winners / all-winners CSV (1 lakh lines, power7) | 21 / 37 / 266 / 336 ms median |
| 8 users analysing at once + 16 threads paging / filtering / winners | 0 errors, every user's result identical to its solo run |
| 2 processes (2 uvicorn workers): one re-uploads the same user 12×, other reads | was 728 crashes (files deleted under the reader) → fixed: 0 errors |
| disk per Power 7 analysis | 774 MB → 513 MB (counts uint16 when they fit, winners int32) |

## Unit / integration tests
`pytest -q`: 71 passed (+ HTTP tests that need fastapi/httpx), including real Postgres for the DB source.
