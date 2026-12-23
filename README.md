# Onboarding Data Desk

When a hospital moves its equipment list into a new system, the spreadsheet has mistakes in it. An importer that guesses puts the wrong date or price in the new system, and nobody notices. This one stops at each unclear row and asks a person.

![The Held rows page. Two rows share tag 000049, and a purchase cost is written as $48k. Each has a place for a decision, a value and a reason.](docs/held-rows.png)

**The result so far.** In the sample, 9 of 24 rows are held at the first load. Five answers settle them all, and the final report accounts for every row.

In [a failure test](evals/CHAOS.md), 20,070 made-up rows went to a stand-in vendor API that failed at random, while the worker was killed 31 times. No record was duplicated, missing or silently changed. 40% of the rows were held for a person.

## Try it in five minutes

Needs Git and Python 3.12 or newer. There is nothing else to install.

```
git clone https://github.com/Zacharon/onboarding-data-desk
cd onboarding-data-desk
python -m desk try
```

On a Mac or Linux, use `python3`. Your browser opens on the sample hospital, and everything you do is deleted when you stop the app with Ctrl+C. If Windows still has a file open, the app says which folder to delete. [FIVE_MINUTE_TEST.md](FIVE_MINUTE_TEST.md) has the customer's answers and what you should end up with.

## Use your own files

Excel files need one extra package. CSV files don't.

Windows:

```
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.txt
.venv\Scripts\python -m desk serve --operator "Your name"
```

Mac or Linux:

```
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements.txt
.venv/bin/python -m desk serve --operator "Your name"
```

Open the link it prints. Then:

1. Create a project and add the equipment and work order files (.csv, .tsv, .txt or .xlsx).
2. Check the suggested columns and approve them.
3. Load, answer the questions about held rows, and load again.
4. Read the go-live report. You can sign off once every check passes.

Keep the link private, because it gives access to the app. Scripts and agents can prepare a load (`python -m desk --help`), but only the web page can approve, decide, undo and sign off.

## Load into an API

By default the "new system" is a local SQLite file. The app can also load into a vendor's API over HTTP. No real vendor is connected. [A stand-in](standin/) fails the way real APIs do, so the hard parts can be tested:

- **An answer gets lost.** Every request is saved with its idempotency key before it is sent. After a timeout or a crash it goes out again with the same key, so nothing is created twice. Until its result is known, nothing can be finished or undone.
- **The vendor is busy or broken.** The app waits as long as the vendor asks, even if that is hours. All workers keep to that time. If the vendor names none, it waits a little longer after each try. It gives up after a set number of tries.
- **The token expired.** It stops at once and says so.
- **A request is too large.** It sends the same records in smaller requests. If an earlier try could still arrive, it waits for that first, for up to an hour, so nothing is created twice.
- **The vendor refuses a row.** That row waits for a person, with the vendor's reason. The rest are loaded.
- **The vendor saved something else.** The report reads every record back and compares every field, including fields nobody asked for. Sign-off is refused until they match.
- **You want to look first, or go back.** A preview shows what would be created, changed and removed, and writes nothing. Undo removes every record this project created, in all its loads and repairs. It doesn't bring back earlier values.

[The runbook](docs/RUNBOOK.md) says how to start it and what to do about each failure. [The design note](docs/DESIGN.md) says why it holds and where it doesn't. [The acceptance page](docs/HANDOFF.md) is for the customer to sign.

## What it does with unclear data

| It sees | It does |
|---|---|
| `3/4/2024` in a column that mixes day-first and month-first | Holds the row |
| `1,5 hrs`, `$1.234`, `$5k`, `June 2015`, `1/1/1900` | Holds the row |
| `#REF!`, `CafÃ©`, `=1+1`, or an ID turned into a date | Holds the row, because the original is lost |
| `26` in a column named "PM Interval (weeks)" | Holds the row, because the new system keeps months |
| Two rows with one tag that differ anywhere, even in a column that isn't moved | Holds both and names the columns |
| Merged cells, hidden Excel rows with data, a second sheet with data, unsaved formulas, or a line break that splits a row | Refuses the file and says where to look |

## Checks and limits

`python -m unittest discover -s tests` runs the tests, with the Python from `.venv`. `python -m evals.chaos --small` runs a small version of the failure test. Both run on Linux and Windows for every change.

- The data, the customers and the vendor API are made up, by the same author as the rules. Passing says nothing about real customer data.
- A real vendor would need its own adapter, and must offer idempotency keys, record versions and lookup by ID.
- Held rows are answered one at a time. For thousands, ask for a cleaner file.
- It can miss plausible mistakes, such as a date typed a year off. It uses English and US dollars.
- There are no user accounts. The link works until the server stops. Anyone with full access to the computer can bypass the review steps, and so can an agent running under your account.
- No outside person has used it, and it hasn't been tried on a Mac or with a screen reader.

Zacharon directed this project. AI wrote the code and tests.
