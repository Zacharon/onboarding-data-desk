# Runbook

For the person running a load into a vendor API. Commands use `python`. On a Mac or Linux, that may be `python3`.

## Settings

| Variable | Meaning |
|---|---|
| `DESK_TARGET_URL` | The vendor's address. Without it, the app loads into a local SQLite file. It must be https, except on this computer |
| `DESK_TARGET_TOKEN` | The bearer token. It is only read from here and never saved |
| `DESK_TARGET_TIMEOUT` | Seconds to wait for one answer. Default 30 |

A data folder remembers its address. For another address, use another folder with `--data`. Back the folder up while the app is stopped, and keep it for as long as you may need to undo: it knows which records are yours.

## Practise with the stand-in

The stand-in is a small vendor API written for this project. It isn't a real product. Terminal 1, on Mac or Linux:

```
STANDIN_TOKEN=practice python -m standin --port 8899 --db vendor.db
```

Terminal 2:

```
export DESK_TARGET_URL=http://127.0.0.1:8899
export DESK_TARGET_TOKEN=practice
python -m desk --data var-practice serve --operator "Your name"
```

In PowerShell, set each variable first, like `$env:STANDIN_TOKEN = "practice"`.

To see failures, save `{"rate_limit": 0.1, "timeout_after_commit": 0.05, "error_before_commit": 0.05}` as `faults.json` and add `--faults faults.json --rate 20 --hang 5` in terminal 1. Set `DESK_TARGET_TIMEOUT=3` in terminal 2. `python -m standin --help` lists every fault.

## Load

1. Open the link that `serve` prints. Create the project and add the files with the customer's own row counts.
2. Review and approve the columns.
3. **See what a load would change.** Nothing is written, here or in the new system. Stop if a number surprises you.
4. **Load.** `serve` starts a worker. You can start more with `python -m desk.worker var-practice --keep-running`.
5. Answer the held rows and load again until none are left.
6. Go through [HANDOFF.md](HANDOFF.md) with the customer, then sign off.

## Watch

- The Overview shows how many steps are done, and the reason if one stopped.
- **How the last load went**, near the bottom of the Go-live report, shows rows per second, requests, retries, rate-limit waits and held rows by reason.
- `requests.jsonl` in the data folder has one JSON line per request, without customer values. For one that went wrong, look at `outcome`, `status`, `try` and `wait_s`. The vendor can look up `key`, which is the idempotency key.
- `python -m desk --data var-practice report "Project name"` prints the report as JSON and exits with 1 if it isn't ready.

## When something goes wrong

| You see | It means | Do this |
|---|---|---|
| "refused the token" | Expired or wrong token. The project stopped at once, without retrying | [Change the token](#change-the-token) |
| "DESK_TARGET_TOKEN isn't set" | The worker started without it | Set it, restart, load again |
| A row held under "The new system says this row is too large" | The vendor, or a proxy in front of it, refused that one record even when sent alone | Shorten its longest field on **Held rows**, or ask the vendor to raise the limit |
| "request is too large (HTTP 413)" | A request with a single record in it was refused, but not because of what is in your file | Ask the vendor about the size limit, then **Load again** |
| "the records are still being taken out" | An undo stopped before it was done. Nothing can be loaded until it is finished | [Finish the undo](#undo) |
| "the first try may still be saved" | A request got no answer, and its retry was refused. The first try could still arrive, and sending the rows again now could make copies | Leave `serve` running. It looks again at the time shown, about an hour later, and goes on by itself. If that try gets no answer either, the hour starts again. If the step had already failed 4 times, it stops instead: press **Load again** after the time shown |
| "asked us to wait until" | The vendor named a time more than 5 minutes away. Nothing is sent before it | Leave `serve` running. It goes on by itself. If it gave up after 5 such answers, **Load again** later |
| "isn't answering properly" | The vendor failed 6 times in a row, or for 5 minutes. The step was tried up to 5 times | Check the vendor's status page. Then **Load again**. It carries on from there |
| "refused a whole batch request" | Wrong address, version or permission | Fix the connection, then **Load again**. The app then finds out whether anything in that request was saved |
| "worker stopped responding" | The worker died 5 times on one step | Look at its output, fix the cause, **Load again** |
| Many rate-limit waits | The vendor's limit is lower than our speed | Nothing. It slows down by itself. Run fewer workers if other users notice |
| A row held under "The new system refused this row" | The vendor said no to that record and gave the reason | Correct it on **Held rows**, or skip it |
| A row held under "The new system already has this ID" | Someone else created a record with that ID | Ask the customer which is right. The app won't change the other one |
| "the project changed while the report was being checked" | Someone answered a row, changed the columns or started a load during the sign-off | Read the new report, then sign off again |
| The report lists differences | Something changed or lost a record after the load, or the vendor saved it wrongly | Find out who changed it first. **Load again and repair** puts back what the file says. It leaves an extra record alone if the app has no note of creating it |
| "The new system didn't answer" page | The report couldn't read the records back | Try again when the vendor is up. Nothing was changed |
| The computer or a worker died | Nothing is lost. The next worker finishes what was sent | Start `serve` again |

Don't edit or delete the databases to clear an error. The list of what was sent and not yet confirmed is in there.

## Change the token

1. Stop `serve` and any workers with Ctrl+C.
2. Get a new token from the vendor and put it in `DESK_TARGET_TOKEN`.
3. Start again with the same data folder and press **Load again**. Finished steps aren't repeated.
4. Revoke the old token at the vendor.

## Undo

At the bottom of the Go-live report, under **Take the records back out**, tick **Yes, remove all of them** and press **Remove all records**. The app deletes every record this project created, in all its loads and repairs, work orders first. You can't undo only the last load, and a value that a repair changed isn't put back first. Then it reads everything back to check they are gone. Records it didn't create aren't touched.

- Undo also deletes records that someone edited after the load. After people start working in the new system, agree with them first.
- If a record can't be deleted because something else uses it, undo stops and says so. Fix that in the new system, then press **Finish taking the records out** on the Overview. Until then the app refuses to load, even if you change an answer or a column.
- The customer's files and your answers stay in the app, so you can load again.

## For agents and scripts

`python -m desk --help` lists the commands. The ones for scripts are `create`, `add`, `suggest`, `preview`, `load`, `work`, `held` and `report`, and they print JSON. Approving columns, answering held rows, undoing a load and signing off exist only on the web page.

`suggest --model claude-sonnet-5-5` adds an AI suggestion through the Claude command line. Only column names are sent. Add `--send-samples` to also send up to four values per column.

For larger made-up files, run `python -m evals.make_hospital fixtures/hospitals`. It writes three hospitals with deliberate mistakes.
