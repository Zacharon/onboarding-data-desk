# Five-minute test

You are moving a small hospital's equipment list into a new system. Its spreadsheets have mistakes in them. The app should stop at each one and ask, instead of guessing. The hospital is made up, and everything you do is deleted when you stop the app.

**Don't ask anyone for help.** If you get stuck, that is the most useful thing you can tell us.

Write down the time you start: ______

## Start it

You need Git and Python 3.12 or newer. There is nothing else to install.

```
git clone https://github.com/Zacharon/onboarding-data-desk
cd onboarding-data-desk
python -m desk try
```

On a Mac or Linux, use `python3` in the last line. Your browser should open. If it doesn't, open the link that was printed.

## Do this

1. Open the Cedar Hollow project. **Review the columns** for Equipment. One field has no column yet: Install date. Find it in the customer's file. The hospital also uses one status word the new system doesn't know. It means Active.
2. Approve the columns. Because you changed one, the app asks you to look again and approve a second time.
3. Review and approve the columns for Work orders. Nothing needs changing.
4. **Load**, then open **Held rows**. Answer the first five questions from the customer's notes below. Leave the last three alone.
5. **Load again** from the Overview, then open the **Go-live report**.

### What the customer told you

| The app asks about | The customer says |
|---|---|
| Two rows with tag `000049` | The bed is right. The fire door was typed in by mistake, so don't load it. |
| `$48k` | It cost $48,000. |
| `June 2015` | The invoice says June 10, 2015. |
| `2/30/2026` | It was February 28, 2026. |
| Tag `50` | It means `000050`. |

The Reason box needs something in it. "Customer confirmed" is fine.

## What you should end up with

- After the first load: 9 rows held.
- After the second load: no rows held, and the report says **Ready to go live**.
- Equipment: 12 rows, 11 loaded and 1 skipped. Purchase cost $375,625.00.
- Work orders: 12 rows, 12 loaded. Total cost $3,825.60.

If your numbers differ, please write down what you got. Don't go back to fix it.

## Tell us

1. Time you finished, or where you gave up: ______
2. The first moment you weren't sure what to do: ______
3. Anything the app said that you didn't understand: ______
4. Did it ever change or drop something without asking you? ______
5. Your numbers, if they differ from the ones above: ______
6. Windows, Mac or Linux, and which browser: ______

Send your answers to the person who gave you this page, or [open an issue](https://github.com/Zacharon/onboarding-data-desk/issues/new). Issues are public, so leave out anything private.
