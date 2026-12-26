# Runbook

For the person running a load into a vendor API. Commands use `python`. On a Mac or Linux, that may be `python3`.

## Settings

| Variable | Meaning |
|---|---|
| `DESK_TARGET_URL` | The vendor's address. Without it, the app loads into a local SQLite file. It must be https, except on this computer |
| `DESK_TARGET_TOKEN` | The bearer token. It is only read from here and never saved |
| `DESK_TARGET_TIMEOUT` | Seconds to wait for one answer. Default 30 |

A data folder remembers its address. For another address, use another folder with `--data`. Back the folder up while the app is stopped, and keep it for as long as you may need to undo: it knows which records are yours.

For Atlas CMMS, leave `DESK_TARGET_URL` empty and set these instead:

| Variable | Meaning |
|---|---|
| `DESK_ATLAS_URL` | Where Atlas's API is, such as `https://atlas.example.com/api`. It must be https, except on this computer |
| `DESK_ATLAS_KEY` | An API key from Atlas. That needs a paid license. It is never saved or shown |
| `DESK_ATLAS_SESSION` | Instead of a key, the `accessToken` of a sign-in. Only for a test copy on this computer. It lasts 30 minutes |
| `DESK_ATLAS_TIMEOUT` | Seconds to wait for one answer. Default 120 |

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

## Send to Atlas CMMS

[ATLAS.md](ATLAS.md) says what was tried on the real product and what Atlas can't hold. Start with a test company in Atlas, not the customer's own.

1. Finish the load first. The go-live report has to be ready.
2. Open **Send to Atlas CMMS** and press **Prepare what would be sent**. This reads Atlas and writes nothing.
3. Check the address, the company number and the account at the top. Read what is left out and why, and the records.
4. Tick the box and press **Approve and send**. `serve` starts a worker. The approval lasts a day and covers only what is on the page.
5. Read the result. It compares every record of the project, also the ones that were already right, and names each one that differs from what was approved.

To compare again later, run `python -m desk atlas check "Project name"`. It changes nothing in Atlas, and exits with 1 if something differs. If the page says "Check again" about that address, this command also takes the message away once no extra copy is left.

Without a key, open **Import by hand instead** on the same page, or run `python -m desk atlas files "Project name"`. Import the files in the order of their numbers, each one once.

| You see | It means | Do this |
|---|---|---|
| "Atlas refused the key" | Wrong or expired key, no license, or an account without enough rights | Fix that in Atlas, then approve again |
| "accepted the assets but they aren't there" | Atlas said yes and saved nothing. Most often a free limit was reached | Search Atlas's server log for the number in the message. Fix the cause, then approve again |
| "leads to a record that isn't from here" | While this was being sent, someone gave that name to another record in Atlas | Look at both records there. Then **Prepare again** after the time in the message |
| "It could still arrive, so it isn't sent again before" | A request got no answer and its records aren't there yet | Leave `serve` running. It looks again at that time and goes on by itself. If the message ends with "the last of 5 tries", it has stopped: approve again after that time |
| "doesn't lead to the location in Atlas that it did" | Someone renamed, added or removed a location with that name | Look at the locations in Atlas, then **Prepare again** |
| "while this was being worked out" | Somebody else prepared or approved a delivery at the same time | Look at what is there now. Nothing was lost |
| "couldn't be reached in time, so nothing was sent" | No connection | It tries again by itself, up to five times. After the last one, approve again |
| "Atlas changed after this was prepared" | Someone added or changed one of these records in Atlas | **Prepare again**, and read it again |
| "doesn't lead to the asset" | Someone renamed an asset, or added one with the same name | Look at the assets with that name in Atlas, then **Prepare again** |
| "Check again" | The computer stopped for over an hour just as a request was leaving, so that request may have been sent twice | Run `python -m desk atlas check "Project name"` with the address the page names. Under `extra_copies` it lists each record too many, by its number in Atlas. Take those out there and run it again. If you removed the other one of the two, the one that is left counts from then on. If a request had no answer, the message can stay for an hour, because it could still arrive |
| "prepared by another version of the app" | The app was updated in between | **Prepare again**, read it and approve |
| "the data changed after this was approved" | An answer, a column or a load changed here | Load again if the page asks for it, then **Prepare again** |
| "the approval is more than a day old" | It ran out before everything was sent | Read it and approve again. What was sent isn't repeated |
| "Different" in the result | Atlas holds something else than what was approved | Look at that record in Atlas. To put it back, **Prepare again** and approve |
| "isn't as it was approved" | Someone changed a record in Atlas while its correction was being sent, or the correction wasn't saved | Look at that record in Atlas. Then **Prepare again** after the time in the message |
| "only part of one request is in Atlas" | Atlas saves a request whole, so someone removed or changed the rest before the app could look | Look at the records it names. Then **Prepare again** after the time in the message. What is there still counts as sent from here, and the page shows what would be created again |
| "another project here" | Two projects in this data folder send a record with the same name to the same company | Finish the one it names, or wait until the time in the message. Then **Prepare again**. A record the other project made is left alone |
| "an import can't empty it" | Your files have no category, location or asset for a record that has one in Atlas | Empty that field in Atlas by hand, then **Prepare again** |
| "isn't known to be from this project" | Atlas already has a record with that barcode, name or title | If it shouldn't be there, remove it in Atlas and **Prepare again**. If it should, leave it |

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

`python -m desk --help` lists the commands. The ones for scripts are `create`, `add`, `suggest`, `preview`, `load`, `work`, `held`, `report` and `atlas`, and they print JSON. Approving columns, answering held rows, undoing a load, signing off and approving what goes to Atlas exist only on the web page. `work` runs queued loads, and sends to Atlas only what a person has already approved.

`suggest --model claude-sonnet-5-5` adds an AI suggestion through the Claude command line. Only column names are sent. Add `--send-samples` to also send up to four values per column.

For larger made-up files, run `python -m evals.make_hospital fixtures/hospitals`. It writes three hospitals with deliberate mistakes.
