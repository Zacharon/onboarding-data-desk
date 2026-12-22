# Chaos run: what counts as a pass

This page was committed before the first measured run. Small runs with 600 rows were used before that, to build the script. The measured results are added below afterwards, good or bad.

## The run

`python -m evals.chaos` does this with a fixed seed. The seed fixes the data, the chances and the plan for the kills. Which request meets which fault still depends on timing, so two runs aren't identical.

1. Makes two fictional hospitals' messy exports with `evals/make_hospital.py`, at least 10,000 rows in total. That script also writes `truth.json`, which says what should happen to every source row and the exact values it should arrive with.
2. Starts the stand-in vendor API (`standin/`, written for this project, not a real product) as its own process. It allows a limited number of requests per second. It also fails at random: 429s, 500s, timeouts and dropped connections before and after the vendor saved the data, writes that land after the caller gave up, and batches it only half processes. It refuses any record that costs more than a set amount. It already holds 50 records that belong to someone else.
3. Loads both projects. While that runs, it kills the worker process again and again, a few requests after each start, with no chance to clean up.
4. Damages the vendor's copy behind the app's back: drops, changes and doubles some records.
5. Asks for a repair with "load again", under the same faults and kills.
6. Undoes one of the two projects, under the same faults and kills.

The checks read the vendor's database file and `truth.json` directly. They don't use the app's own report, except where the report is the thing being checked.

## Pass criterion

All of these, or the run fails:

| | Measure | Must be |
|---|---|---|
| 1 | Source rows | at least 10,000 (the small version for CI is exempt) |
| 2 | Workers killed during the first load | at least 10 (small version: at least 2) |
| 3 | Duplicate records after the load | 0 |
| 4 | Records the vendor ever created, by its own counter, beyond one per loaded row | 0 |
| 5 | Rows that should be in the vendor's system and aren't | 0 |
| 6 | Records there that shouldn't be | 0 |
| 7 | Records with any field different from the truth | 0 |
| 8 | Rows that don't end as exactly one of loaded, merged or held, as the truth says | 0 |
| 9 | Damaged records the app's report misses, or names wrongly | 0 |
| 10 | Sign-off while records are damaged | refused |
| 11 | Checks 3, 5, 6 and 7 after the repair | all 0 |
| 12 | Records of the undone project left behind | 0 |
| 13 | Records of the other project, or of someone else, changed by the undo | 0 |
| 14 | Times the token appears in the data folder, the logs or the workers' output | 0 |

Speed is reported but has no pass mark, because the stand-in's rate limit and this PC decide most of it.

## Result

Run twice on 2026-12-22 with seed 20261222 and Python 3.14.5, on a Windows PC that was busy with other work: `python -B -m evals.chaos --out evals/chaos_result.json`. **All 14 checks passed both times.** The first run used commit `c4b9f39`. A bug in the job queue was fixed after it (see below), so the test was run again on the fixed code, commit `8068b37`. The table and [chaos_result.json](chaos_result.json) show the second run.

| Measure | Result |
|---|---|
| Source rows | 20,070 |
| Loaded, merged, held | 11,967 + 37 + 8,066. All 20,070 rows ended as the truth says |
| Workers killed | 31 during the load, 5 during the repair, 3 during the undo |
| Duplicate, missing, extra or changed records | 0 |
| Requests during the load | 427: 366 fine, 18 rate-limited, 20 server errors, 12 timeouts, 11 dropped |
| Steps that had to be repeated | 31. Nobody had to press "load again" |
| Damaged records | 150, all found and named correctly. Sign-off was refused, and the repair put all of them right |
| After the undo | 0 records of that project left, 0 other records touched |
| Time for the load | 255 seconds, or 79 source rows a second. The first run took 216 seconds, or 93 a second |

**About the speed.** The stand-in allowed 20 requests a second. The time includes 1.5 seconds for each timeout, and the wait of up to 2 seconds before a new worker may take over from a killed one. A real vendor would give a different number.

**About the held rows.** 40% is a lot. 3,802 rows were held because the made-up files mix day-first and month-first dates, so a date like 3/4/2024 can't be read safely. Another 4,693 are work orders whose equipment isn't loaded, mostly because it is held itself. A row can have more than one reason. The app has no way to answer thousands of rows at once. With a real file like this, the person should ask the customer for a cleaner export, or choose one date order for the column if the customer confirms it.

**Could it fail at all?** With the idempotency keys deliberately broken, so that each try used a new key, the small version failed: 166 duplicate records, and 366 created beyond one per row.

**Bugs.** Neither run found one. The tests around them did:

- Undo stopped without reading back when the vendor said it had deleted a record that was still there.
- The report crashed when a record came back with a field missing.
- Found after the first run, when the unit tests ran on a busy PC: a worker that had to wait for the database could get a job whose time limit was already over. Another worker then took the same job. No data was at risk, but a job is only tried five times, so a load could stop for no good reason.

**What it doesn't show.** One seed, one PC and two runs at this size. The faults are the ones the author thought of. A real vendor can fail in other ways.
