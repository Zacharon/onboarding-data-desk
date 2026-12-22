# Onboarding Data Desk

When a hospital moves its equipment list into a new system, the spreadsheet has mistakes in it. An importer that guesses puts the wrong date or price in the new system, and nobody notices. This one stops at each unclear row and asks a person.

![The Held rows page. Two rows share tag 000049, and a purchase cost is written as $48k. Each has a place for a decision, a value and a reason.](docs/held-rows.png)

**The result so far:** in the small sample, 9 of 24 rows are held at the first load. Five answers settle all of them, and the final report accounts for every row. That is a made-up hospital, with mistakes chosen by the same author as the rules. No outside person has used the app yet.

## Try it in five minutes

Needs Git and Python 3.12 or newer. There is nothing else to install.

```
git clone https://github.com/Zacharon/onboarding-data-desk
cd onboarding-data-desk
python -m desk try
```

On a Mac or Linux, use `python3`. Your browser opens on the sample hospital, and everything you do is deleted when you stop the app. [FIVE_MINUTE_TEST.md](FIVE_MINUTE_TEST.md) has the customer's answers and what you should end up with. If you have never seen this app, following that page and telling us where you got stuck is the most useful help there is.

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

For larger made-up files, run `python -m evals.make_hospital fixtures/hospitals` with the Python from `.venv`. It writes three hospitals with deliberate mistakes.

The link gives access to the app, so keep it private, and use a computer you trust. The default name rules work offline. Use only data you have permission to share.

### For agents and scripts

`python -m desk --help` lists the commands. The ones for scripts are `create`, `add`, `suggest`, `load`, `work`, `held` and `report`, and they print JSON. Approving columns, answering held rows, undoing a load and signing off exist only on the web page.

`suggest --model claude-sonnet-5-5` adds an AI suggestion through the Claude command line. Only column names are sent. Add `--send-samples` to also send up to four values per column.

## What it does with unclear data

| It sees | It does |
|---|---|
| `3/4/2024` in a column that mixes day-first and month-first | Holds the row |
| `1,5 hrs`, `$1.234`, `$5k`, `June 2015`, `1/1/1900` | Holds the row |
| `#REF!`, `CafÃ©`, `=1+1`, or an ID turned into a date | Holds the row, because the original is lost |
| Real dates that never pass the 12th beside typed dates that always do | Holds them, because a spreadsheet probably switched day and month |
| `26` in a column named "PM Interval (weeks)" | Holds the row, because the new system keeps months |
| `N/A`, `TBD`, `-` | Reads it as empty and counts it in the report |
| A total, a heading or repeated column names among the rows | Holds the row |
| Two rows with one tag that differ anywhere, even in a column that isn't moved | Holds both and names the columns |
| Merged cells, hidden Excel rows with data, a second sheet with data, unsaved formulas, or a line break that splits a row | Refuses the file and says where to look |

## Checks and limits

The "new system" here is a local SQLite database, not a real hospital product. The link works for the entire server session. There are no individual user accounts. Anyone with full access to the computer can bypass the review steps, including an agent running under your account. The action log has no dedicated page. No outside person has used it, and it hasn't been tested with a screen reader.

Run `python -m unittest discover -s tests` with the Python from `.venv`. One of the tests walks through FIVE_MINUTE_TEST.md and checks the numbers it promises. The demo uses English and US dollars. It can miss plausible mistakes such as a date typed a year off. The generator and cleaning rules share an author. Passing these tests does not establish accuracy on real customer data.

Zacharon directed this project. AI wrote the code and tests.
