# Onboarding Data Desk

When a hospital moves its equipment list into a new system, the spreadsheet has mistakes in it. An importer that guesses puts the wrong date or price in the new system, and nobody notices. This one stops at each unclear row and asks a person. It knows two kinds of business, hospitals and vehicle fleets, and it can send the clean records to Atlas CMMS.

## Five questions from a sample import

A bed and a fire door share an asset tag. A work order for a broken caster points to that tag. Which record gets the repair?

Open each question to see what the fictional hospital confirmed. The first import loaded 15 of 24 rows. Six rows needed a decision and three work orders had to wait for their equipment records.

<details>
<summary>1. Which item keeps tag 000049?</summary>

The hospital confirms that Bed E21 owns the tag. Exclude the duplicate Fire Door D9 and record why. Work order CH2009 now points to the bed, regardless of which row came first.

</details>

<details>
<summary>2. What did the hospital pay for Autoclave F1?</summary>

The sheet says `$48k`. The buyer confirms **$48,000.00**. The importer can now load the autoclave and its annual maintenance order, CH2010.

</details>

<details>
<summary>3. Which day in June 2015 was Ventilator A2 installed?</summary>

The invoice gives **June 10, 2015**. Save `2015-06-10` and link the alarm repair, CH2004.

</details>

<details>
<summary>4. When did work order CH2008 open?</summary>

The sheet says February 30. The hospital confirms **February 28, 2026**. Save the correction and keep the original value in the review history.

</details>

<details>
<summary>5. Do tags 50 and 000050 refer to the same item?</summary>

For work order CH2007, yes. The spreadsheet dropped the leading zeros. The hospital confirms the order belongs to Infusion Pump A19, tag `000050`.

</details>

**After review, 23 rows loaded, one was excluded and none were left waiting.** [Run the importer](#try-it-in-five-minutes) to reproduce the result. For an offline walkthrough, [open the HTML file](docs/review-sample.html), choose **Download raw file** and open it in a browser.

![The Held rows page. Two rows share tag 000049, and a purchase cost is written as $48k. Each has a place for a decision, a value and a reason.](docs/held-rows.png)

In [a failure test](evals/CHAOS.md), 20,070 made-up rows went to a stand-in vendor API that failed at random, while the worker was killed 31 times. No record was duplicated, missing or silently changed. 40% of the rows were held for a person.

## Try it in five minutes

Needs Git and Python 3.12 or newer. There is nothing else to install.

```
git clone https://github.com/Zacharon/onboarding-data-desk
cd onboarding-data-desk
python -m desk try
```

On a Mac or Linux, use `python3`. For a fleet of delivery vans instead, add `--pack fleet`. That one has no answer sheet yet. Your browser opens on the sample hospital, and everything you do is deleted when you stop the app with Ctrl+C. If Windows still has a file open, the app says which folder to delete. [FIVE_MINUTE_TEST.md](FIVE_MINUTE_TEST.md) has the customer's answers and what you should end up with.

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

1. Create a project, choose what the customer keeps track of, and add the files (.csv, .tsv, .txt or .xlsx).
2. Check the suggested columns and approve them.
3. Load, answer the questions about held rows, and load again.
4. Read the go-live report. You can sign off once every check passes.

Keep the link private, because it gives access to the app. Scripts and agents can prepare a load (`python -m desk --help`), but only the web page can approve, decide, undo and sign off.

## Send to Atlas CMMS

[Atlas CMMS](https://github.com/Grashjs/cmms) is maintenance software with a documented import. Once the go-live report is ready, **Send to Atlas CMMS** shows every record and the exact text of every request. Nothing is sent until a person ticks the box and approves. If the content, the address or the account changes, it needs a new approval. A run that was interrupted looks at what already arrived before it carries on. At the end every record is read back and compared, also the ones that were already right. Atlas can't refuse a repeated request, so a second copy can't be ruled out completely. [The Atlas page](docs/ATLAS.md#what-the-app-doesnt-do) says when that can happen and how you would see it. You can also save Excel files for Atlas's own import page.

**Tested on the real product:** the made-up files of both packs went into Atlas CMMS 1.9.0 on a local copy, with a worker ended halfway. All 47 records read back as approved and none were made twice.

**Not tested on it:** an API key, because Atlas only gives those out with a paid license, so the run signed in as a person. Also not its hosted service, its import page, more than 49 records in one request, or real customer data. The automated tests use a stub, not the product.

[The Atlas page](docs/ATLAS.md) has the results, the source files the format comes from, and what Atlas can't hold.

## Load into another API

By default the "new system" is a local SQLite file. The app can also load into a vendor's API over HTTP. No real vendor is connected this way. [A stand-in](standin/) fails the way real APIs do, so the hard parts can be tested:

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

## Another kind of business

A pack is one JSON file in [packs/](packs/). It names the fields, the column names and words customers use for them, the checks for each, and where each one goes in Atlas. [The fleet pack](packs/fleet.json) for vehicles and repair orders was added that way.

## Checks and limits

`python -m unittest discover -s tests` runs the tests, with the Python from `.venv`. `python -m evals.chaos --small` runs a small version of the failure test. `python -m evals.atlas_run` takes both samples from messy files to the Atlas stub, and is also one of the tests. They run on Linux and Windows for every change.

- The data, the customers and the vendor API are made up, by the same author as the rules. Passing says nothing about real customer data.
- Any vendor other than Atlas would need its own adapter. For the same guarantees it must offer idempotency keys, record versions and lookup by ID.
- The app never deletes anything in Atlas, and undo doesn't reach it.
- Held rows are answered one at a time. For thousands, ask for a cleaner file.
- It can miss plausible mistakes, such as a date typed a year off. It uses English and US dollars.
- There are no user accounts. The link works until the server stops. Anyone with full access to the computer can bypass the review steps, and so can an agent running under your account.
- No outside person has used it, and it hasn't been tried on a Mac or with a screen reader.

Zacharon directed this project. AI wrote the code and tests.
