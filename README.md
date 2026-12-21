# Onboarding Data Desk

Review messy equipment and work order spreadsheets before loading them into a local SQLite database. Check suggested column mappings, resolve held rows and inspect the final report. The included generator creates three fictional hospital datasets with deliberate mistakes.

Use synthetic files on a trusted computer. The local link grants access to the app, so keep it private. The default name rules work offline. An optional model can receive column names or sample values. Use only data you have permission to share.

## Run it

Needs Python 3.12 or newer.

```
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r requirements.txt
.venv\Scripts\python -m desk serve --operator "Your name"
```

Open the link it prints. Then:

1. Create a project and add the equipment and work order files (.csv, .tsv, .txt or .xlsx).
2. Check the suggested columns and approve them.
3. Load, answer the questions about held rows, and load again.
4. Read the go-live report. You can sign off once every check passes.

To try it with made-up hospitals, run `.venv\Scripts\python -m evals.make_hospital fixtures/hospitals` first and use the files it writes.

### For agents and scripts

`python -m desk --help` lists the commands: `create`, `add`, `suggest`, `load`, `work`, `held` and `report`. They print JSON. Approving columns, answering held rows, undoing a load and signing off exist only on the web page.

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

The link works for the entire server session. There are no individual user accounts. Anyone with full access to the computer can bypass the review steps, including an agent running under your account. The action log has no dedicated page. No outside user or screen reader testing has been done.

Run `python -m unittest discover -s tests` in the activated environment. The demo uses English and US dollars. It can miss plausible mistakes such as a date typed a year off. The generator and cleaning rules share an author. Passing these tests does not establish accuracy on real customer data.

Zacharon directed this project. AI wrote the code and tests.
