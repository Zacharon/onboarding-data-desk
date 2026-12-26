# Why the load into a vendor API holds, and where it doesn't

The app loads into one of two targets. The default is a local SQLite file, where one transaction does the whole job. The other is an API reached over HTTP (`desk/http_target.py`). A request can get lost after the vendor saved it, so that one needs more care. This page is about the second.

The vendor here is a stand-in written for this project (`standin/`). Each guarantee below depends on something the vendor does, so that is the first thing to check with a real one.

## What each guarantee rests on

**A lost answer doesn't create a record twice.** Before a batch is sent, it is written to a local outbox with a random idempotency key. It leaves the outbox when the vendor gives a definite answer. After a timeout, a dropped connection, a 500 or a killed worker, the same bytes go out again with the same key, and the vendor returns its first answer instead of creating more. A new worker finishes the outbox before it starts anything else. While a result is unknown, the request stays in the outbox, and neither a load nor an undo can finish.
Just before every try, the worker checks that no other worker has taken over its job, that the request is still open, and that its key is less than 12 hours old. A paused worker that wakes up late stops there.
*Needs:* a vendor that remembers keys for at least 12 hours. After that the app stops trusting a key. It looks for records with the request's own source tag, adopts them if they are there, and sends the request again if they aren't.

**No row is lost.** A chunk of rows is a job in a durable queue. It is done only when every row in it was confirmed or held with a reason. A killed worker's lease runs out and another worker takes the job.

**An old worker can't overwrite a newer one.** Each job has a rising token, checked in the same local transaction that writes the outbox and again before each try. A worker that lost its job can't finish it, or stop anyone else's. The vendor doesn't know these tokens. An old request that is already on its way is stopped by the vendor instead: a create gets the first answer back, and updates and deletes name the version they expect.
*Needs:* keys, and versions or `If-Match`.

**Records from someone else are left alone.** Every record the app creates carries a source tag with this data folder's ID, the project, the file and the row. If an ID exists without that tag, the row is held.
*Needs:* a field to store the tag in, and lookup by external ID.

**The report doesn't trust the load.** It reads all pages back and compares every field with what the source rows should give, by name and exact value. A field that is missing, or that nobody asked for, is a difference, even when it is empty. It finds missing, extra, doubled and changed records, whatever the vendor's answers said. Each source row must be loaded, merged, skipped or held. Sign-off runs the same report again and refuses if anything differs. It also refuses if a decision, a mapping or a step changed on this side while the report was running. That check and the signature are one transaction.

**Undo is proved.** It deletes every record the project created, in all its loads and repairs, work orders first. Then it reads all pages again, and it isn't finished while one of those records is still there. A record whose ID was changed in the new system is found by the vendor's own ID. An undo that stopped halfway has to be finished before anything can be loaded again. It doesn't put back the values a record had before a repair changed it. The app doesn't keep those.

**The preview writes nothing.** It plans removals with the same code as the repair, and saves nothing here or at the vendor.

## When it stops instead of retrying

| Answer | What happens |
|---|---|
| `Retry-After` on a 429 or a server error | Saves the time, waits that long plus a little at random, and tries again. Every worker on the same data folder looks at the saved time before each try, so none of them asks sooner. If the wait is more than 5 minutes, the job goes back to the queue until then. A vendor that asks for more than a day is asked again after a day |
| 500, timeout, dropped connection | Waits 0.25 s, doubling to 8 s, at random between half and all of that. After 6 failures the job goes back to the queue, up to 5 times |
| 401 or 403 | Stops the whole project. More tries can't help and could lock the account |
| One record refused | Holds that row with the vendor's reason and loads the rest |
| 413, the request is too large | Sends the same records in requests half the size, down to one record. A record that is too large alone is held. If an earlier try of that request got no answer, it first looks for what that try saved. Unless everything in it is there, the rest may still land, so the project waits until an hour after it was sent, then looks again. Without that wait, a late write would make copies |
| A whole request refused in another way | Stops. The connection is wrong, not the data. The status decides this, even if the body can't be read. If the body isn't JSON, something in between may have answered after passing the request on, so the request stays open and its result stays unknown |

## Where it doesn't hold

- **A worker freezes between its last check and the send, for longer than the vendor remembers keys.** The app can't stop that request. If its records were undone meanwhile, they come back, and the next report shows them. Only the vendor can close this gap, by refusing a second record with the same ID or an outdated token.
- **A write lands more than an hour after it was sent**, and the retry was refused, for example as too large. The app has let go of that request by then, so the late write makes copies. The next report shows them. The hour is `LATE` in `desk/http_target.py`.
- **A vendor without idempotency keys.** A create that timed out may still land after the app has looked and found nothing. The report would show the copy and a repair would remove it, but it would have existed.
- **Someone creates the same ID at the same moment**, between the lookup and the create. The report shows it. The app doesn't delete either one.
- **The data folder is lost.** The source tag's ID is in it. Without it, the app treats its own old records as someone else's. Back the folder up.
- **The vendor changes during the read.** Pages aren't a snapshot. A change made after its page was read shows up at the next report. The same goes for a change just before the signature is saved.
- **A person edits a record this load created.** The report shows the difference. A repair puts the source value back, and undo deletes the record.
- **An extra record has this project's tag, but the app has no note of creating it.** The report shows it. A repair leaves it alone, and undo deletes it.
- **Work orders for equipment that was already in the new system.** They are held, because the app only links to records it loaded.
- **The preview can't know what the vendor will refuse.** It counts those rows as created.
- **One operator, one computer.** The page has no user accounts. The databases and the log are only as private as the folder they are in. The databases hold customer values. The request log doesn't.

## Atlas CMMS is different

Atlas has no idempotency keys and no record versions, and it answers "success" even when it saved nothing. So it doesn't use the outbox above. It has its own sender in `desk/delivery.py`, which sends the records of the local copy.

**A person approves the exact text.** Preparing stores the whole content: every request as the text that will go out, the address, the account, and what is left out. The approval is the SHA-256 of all that. Just before each request the sender checks that the stored text still has that hash, that the approval is less than a day old, and that nothing changed in the project. It sends the stored text and makes nothing new. The command line and scripts have no way to approve.

**An interrupted run looks before it sends again.** Each request is marked as sent when the connection is open and only the sending is left. A worker that was asleep finds out there that somebody else took over. Whoever carries on looks for its records first. Atlas saves a request whole or not at all. So one new record from this account, under a name that wasn't there just before, shows that all of it arrived. If none is there, the first try could still arrive, so it waits an hour before it sends the request again. If a request holds only corrections, each of them has to have every approved field and link. Somebody else's edit isn't taken for one. Either way, the comparison at the end looks at every field, so an edit that came after the request is named there. The one exception is a new title, below.

**It only takes records for its own if its account made them.** Atlas says who created each record. A record with the right title that somebody else made is left alone, and the delivery stops. A new location also has to be one that wasn't there when the plan was made. Another project in the same data folder must not have sent that name since. Its other fields may have been edited in the meantime. It still counts, and the comparison names what is different.

**One name belongs to one project.** Two projects in a data folder can send to the same company. Before a request leaves, its names are reserved in the same step that marks it as sent. Another project can't send them until there is an answer or an hour has passed, and it has to look in Atlas again after that. Only a worker whose turn it still is can write down the numbers of what arrived.

**A name has to lead to the record that was approved.** Atlas links by name, so the app keeps the number of every location and asset it uses or makes. Before each request it looks again whether the names still lead to those numbers.

**It doesn't overwrite what someone did meanwhile.** For each record that would be replaced, the plan keeps what Atlas held. If that is different just before the request, it stops.

Where it doesn't hold:

- **A request arrives more than an hour late.** Then work orders and locations are there twice. Assets aren't, because Atlas refuses a second one with the same barcode. If the readback was already done, only `python -m desk atlas check` shows it.
- **The computer sleeps for more than an hour between the last look at the clock and the sending,** and the connection survives that. The worker notices afterwards that a second request went out. The page then says "Check again", with the names and the address, until a comparison there finds no extra copy under any of those names. If that worker's process ends before it can write this down, only `python -m desk atlas check` shows it.
- **The same records arrive some other way from the same account,** while a lost request is being waited for. Another data folder with the same files could do that. They count as the ones that were sent, because nothing in Atlas tells them apart. The comparison names every field that is different. The reservation of names only covers one data folder.
- **Someone gives a new work order or location another name before the app has found it,** while an answer is missing. Atlas can only be searched by the name, so the app takes the record for one that didn't arrive. Once it is sent again, both are there, and no report names the renamed one. An asset is found by its barcode.
- **Someone changes a record in the moment between the last look and the request.** The import overwrites it. Atlas offers no way to prevent that.
- **Someone adds a record with the same name or title in that moment.** The readback shows it as there twice.
- **The data folder is lost.** It holds Atlas's own IDs for the records. Without it, they count as somebody else's and are left alone.
- **Someone with full access to this computer** can change the database and the hash together. The approval protects against mistakes and against agents that use the commands, not against that.

## Connecting another vendor

Change `_once`, `_lookup`, `_send` and `read` in `desk/http_target.py`: the addresses, the login and the shape of a record. The outbox, the queue, the report and undo stay. Leave out, in `read`, any field the vendor adds by itself, or the report counts it as a difference. Add the vendor's error codes to `WORDS`. A code that isn't there is shown as "other", because a vendor's own text could contain the token. Then run the tests and the chaos run against a copy of that vendor's behaviour before any customer data goes near it.
