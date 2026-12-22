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
