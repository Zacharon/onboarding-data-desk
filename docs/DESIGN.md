# Why the load into a vendor API holds, and where it doesn't

The app loads into one of two targets. The default is a local SQLite file, where one transaction does the whole job. The other is an API reached over HTTP (`desk/http_target.py`). A request can get lost after the vendor saved it, so that one needs more care. This page is about the second.

The vendor here is a stand-in written for this project (`standin/`). Each guarantee below depends on something the vendor does, so that is the first thing to check with a real one.

## What each guarantee rests on

**A record is never created twice.** Before a batch is sent, it is written to a local outbox with a random idempotency key. It leaves the outbox when the vendor gives a definite answer. After a timeout, a dropped connection, a 500 or a killed worker, the same bytes go out again with the same key, and the vendor returns its first answer instead of creating more. A new worker finishes the outbox before it starts anything else.
*Needs:* a vendor that remembers keys. After 12 hours the app stops trusting a key. It looks up each ID instead and adopts any record that carries its own source tag.

**No row is lost.** A chunk of rows is a job in a durable queue. It is done only when every row in it was confirmed or held with a reason. A killed worker's lease runs out and another worker takes the job.

**An old worker can't overwrite a newer one.** Each job has a rising token, checked in the same local transaction that writes the outbox. The vendor doesn't know these tokens. An old request that arrives late is stopped by the vendor instead: updates and deletes name the version they expect.
*Needs:* versions, or `If-Match`.

**Records from someone else are left alone.** Every record the app creates carries a source tag with this data folder's ID, the project, the file and the row. If an ID exists without that tag, the row is held.
*Needs:* a field to store the tag in, and lookup by external ID.

**The report doesn't trust the load.** It reads all pages back and compares every field with what the source rows should give. It finds missing, extra, doubled and changed records, whatever the vendor's answers said. Each source row must be loaded, merged, skipped or held. Sign-off runs the same report again and refuses if anything differs.

**Undo is proved.** It deletes what this load created, newest kind first, then reads all pages again. It isn't finished while one of those records is still there.

## When it stops instead of retrying

| Answer | What happens |
|---|---|
| 429 | Waits as long as `Retry-After` says, plus a little at random |
| 500, timeout, dropped connection | Waits 0.25 s, doubling to 8 s, at random between half and all of that. After 6 failures the job goes back to the queue, up to 5 times |
| 401 or 403 | Stops the whole project. More tries can't help and could lock the account |
| One record refused | Holds that row with the vendor's reason and loads the rest |
| A whole request refused | Stops. The connection is wrong, not the data |

## Where it doesn't hold

- **A vendor without idempotency keys.** A create that timed out may still land after the app has looked and found nothing. The report would show the copy and a repair would remove it, but it would have existed.
- **Someone creates the same ID at the same moment**, between the lookup and the create. The report shows it. The app doesn't delete either one.
- **The data folder is lost.** The source tag's ID is in it. Without it, the app treats its own old records as someone else's. Back the folder up.
- **The vendor changes during the read.** Pages aren't a snapshot. A change made after its page was read shows up at the next report.
- **A person edits a record this load created.** The report shows the difference. A repair puts the source value back, and undo deletes the record.
- **Work orders for equipment that was already in the new system.** They are held, because the app only links to records it loaded.
- **The preview can't know what the vendor will refuse.** It counts those rows as created.
- **One operator, one computer.** The page has no user accounts. The databases and the log are only as private as the folder they are in. The databases hold customer values. The request log doesn't.

## Connecting a real vendor

Change `_once`, `_lookup`, `_send` and `read` in `desk/http_target.py`: the addresses, the login and the shape of a record. The outbox, the queue, the report and undo stay. Then run the tests and the chaos run against a copy of that vendor's behaviour before any customer data goes near it.
