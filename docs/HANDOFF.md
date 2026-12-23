# Go-live acceptance

One page for the customer to sign. Each line names the place in the app that proves it. If a line can't be ticked, don't go live.

Customer: ______________________  Project: ______________________  New system address: ______________________

| | What we agree | Where to check it | OK |
|---|---|---|---|
| 1 | Every file we sent is in the project | Go-live report: *Every expected file was added* | ☐ |
| 2 | The number of rows is the number we counted ourselves | Report: *row count matches the customer's count*. It only appears if the count was entered with the file | ☐ |
| 3 | We agree with where each column goes | Report: *mapping approved*. Open **See the columns** on the Overview | ☐ |
| 4 | We looked at what would change before anything was written | **See what a load would change**, on the Overview | ☐ |
| 5 | Every row was loaded, merged, skipped or held. None is unexplained | Report: *every source row is accounted for* | ☐ |
| 6 | Nobody is still owed an answer about an unclear row | Report: *no rows are waiting for a decision* | ☐ |
| 7 | We agree with each answer, and with each row that was skipped | **Held rows**, under **Answers already given** | ☐ |
| 8 | The new system holds these records from our files, and no extra ones from this project | Report: *the new system holds exactly the loaded rows* | ☐ |
| 9 | Every field in the new system matches our file, and none was added or left out | Report: *stored values match the source* | ☐ |
| 10 | Every work order that names a piece of equipment points to one that was loaded. A work order without an asset tag isn't checked | Report: *every asset tag points to a loaded record* | ☐ |
| 11 | None of our IDs is also used by a record from somewhere else | Report: *no ID is also used by a record this load didn't create* | ☐ |
| 12 | We opened five records we know well in the new system, and they are right | By eye, in the new system: ____ ____ ____ ____ ____ | ☐ |
| 13 | We know that undo deletes every record this project created, from all its loads and repairs, and doesn't bring back earlier values | **Take the records back out**, and [the runbook](RUNBOOK.md#undo) | ☐ |
| 14 | We know who to call, and until when undo is still sensible | Name: ______________ Until: ______________ | ☐ |

The report says **Ready to go live** only when all of its checks pass, and the app refuses a sign-off before that. Lines 4, 7, 12, 13 and 14 need a person. The app can't check them.

Loading again after the sign-off cancels it. So does an update of the app, if it changes what the report says. Then read the new report and sign again.

Signed for the customer: ______________________  Date: ______________

Signed for the team that loaded the data: ______________________  Date: ______________
