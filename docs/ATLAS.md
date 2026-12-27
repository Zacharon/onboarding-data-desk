# Sending to Atlas CMMS

[Atlas CMMS](https://github.com/Grashjs/cmms) is maintenance software that a company can host itself. This page says how the app sends records to it, where the format comes from, and what was and wasn't tried on the real product.

Only version 1.9.0 was used. For another version, compare the files listed below and do the run again before any customer data goes near it.

## What was tried on the real product

On 2026-12-26 the made-up files of both packs went into Atlas CMMS 1.9.0, running in a container on a developer's computer. The image was `intelloop/atlas-cmms-backend:v1.9.0` (`sha256:07b6e0ab5114bc8d726232af9aef73f2a0c2e9e866083f258d4ac5fd8a5573da`) with an empty PostgreSQL 16 database. It was removed afterwards. [The result](../evals/atlas_result.json) is from `python -m evals.atlas_run --url http://127.0.0.1:18080`.

| | Hospital | Vehicle fleet |
|---|---|---|
| Rows in the files | 24 | 20 |
| Rows held for a person at the first load | 9 | 9 |
| Records sent | 26 (3 locations, 11 assets, 12 work orders) | 21 (2 locations, 9 assets, 10 work orders) |
| Records in Atlas before the approval | 0 | 0 |
| Records created, after the worker's process was ended before it read the answer to the work orders | 26, none twice | 21, none twice |
| Records that read back as approved | 26 | 21 |
| Sent by a second run | 0 | 0 |
| Data changed after an approval | Stopped, nothing sent | Stopped, nothing sent |
| The correction, approved again | Same record changed, none added | Same record changed, none added |
| A record changed in Atlas behind the app's back | Named, with its fields | Named, with its fields |

The run waited because Atlas really did answer "too many requests". Three more cases were tried by hand on such a copy. Renamed assets and their work orders were corrected together. A work order moved to another asset. A delivery to a copy that had reached its free limit stopped and said so.

A review by another AI model then found three mistakes in the sending code. They were fixed, and the whole run above was done again with the fixed code. Two of the fixes were also tried by hand on an empty copy:

- **A location that became another one.** After the approval, the name North Yard was given to another location. The delivery stopped before anything was created.
- **A worker that woke up late.** The first worker was held just before it sent the work orders. A second one finished the job more than an hour later, by a clock moved forward. The first one then found that its turn was over and sent nothing, so each work order was there once.

A second review found four more. They were fixed too, and on the same day the whole run was done once more on a new copy, with the result in the table. These cases were tried by hand on an empty copy:

- **A new location that changed places.** Right after the app created North One, that name was given to another location. The delivery stopped before it made an asset.
- **The same work order from somebody else.** A request was lost on the way, and the same work order was added under another account. The account was changed in the copy's database for this. The app stopped, didn't take it for its own, and left it out of the next plan.
- **A second copy that nothing could prevent.** The first worker was held after its last look at the clock, for more than an hour by a clock moved forward, while a second one finished. The work order was there twice. The app then showed "Check again", and `atlas check` named it. After the extra one was deleted, the check found everything right.
- **A record that was already right.** While a correction of one asset was being sent, another asset was changed in Atlas. The result named it: 3 of 4 records as approved.

A third review found seven more, most of them about rare timing. They were fixed, and the whole run was done again on a new copy, with the result in the table. These cases were tried by hand on an empty copy:

- **Two projects with the same work order.** Both were approved for one company. The second sent its order just before the first one's left. The first stopped and named the other project, the order was there once, and the next plan left it alone.
- **A field that Atlas can't empty.** An import without a location left the old one in place. When the site was then taken out of the customer's file, the app sent nothing and said why before anybody approved.
- **Somebody else's edit during a lost correction.** A correction was lost on the way, and the work order got another priority in the copy's database. An hour later, by a clock moved forward, the app stopped instead of counting the correction as done. After a new approval the record was as approved.

A fourth review found six more. They were fixed, and the whole run was done again on a new copy, with the result in the table. A fifth found a wrong turn when somebody had changed only the capitals of an asset's name. The cases from these two reviews were tested only against the stub.

A script answered the held rows and approved, playing the person. It used the same functions as the web page. The page itself was only tested against the stub.

## What was not tried

- **An API key.** Atlas gives out and accepts keys only with a paid license. Without one it answered "Access denied" when a key was asked for. The run signed in as a person instead, which the app allows only for a copy on the same computer. The app sends the key in the `x-api-key` header, as Atlas's own API description says, but nobody has seen that work.
- **Atlas's hosted service**, or a copy behind a web address with https.
- **Clicking through Atlas's import page.** The Excel files were read with the same library and the same column matching as that page (SheetJS 0.18.5 and closest-match 1.3.3). Every cell came out the same as in the API requests.
- **More than 49 records in one request.** Requests of 100, and 460 records in one delivery, were only sent to the stub.
- **Other ways to lose an answer**, such as a timeout or a server error after the save. Those were only tried on the stub.
- **A company that uses another language than English.** Atlas reads the words for an asset's status in the company's language, and takes an unknown word as Operational. The report would show the difference.
- **Real customer data.**

The stub is `standin/atlas.py`. It was written from the source files below and then corrected to match what the real copy did. The tests in `tests/test_atlas.py` all use it, so passing them says nothing new about the product.

## Where the format comes from

Atlas's website doesn't describe the format field by field, so it was read from the source at tag [v1.9.0](https://github.com/Grashjs/cmms/tree/v1.9.0) (commit `fc27abfdf2536d3c62e85fef45aee0a977ed2e93`). Paths are under `api/src/main/java/com/grash/`, unless they start with `api/` or `frontend/`.

| Question | Files |
|---|---|
| Fields of an import | `dto/imports/AssetImportDTO.java`, `WorkOrderImportDTO.java`, `LocationImportDTO.java` |
| Column names of the files | `api/src/main/resources/import-templates/en/asset.csv`, `work_order.csv`, `location.csv`; `frontend/src/utils/states.ts`; `frontend/src/content/own/Imports/index.tsx` |
| Addresses and answers | `controller/ImportController.java`, `service/AsyncImportService.java` |
| What an import does with a record | `service/ImportService.java`, `AssetService.java`, `WorkOrderService.java`, `LocationService.java`, `utils/Helper.java`, `utils/Sanitizer.java` |
| Words for status and priority | `model/enums/AssetStatus.java`, `Status.java`, `Priority.java`; `api/src/main/resources/messages.properties` |
| Search and reading back | `advancedsearch/`, `controller/AssetController.java`, `WorkOrderController.java`, `LocationController.java`, `AuthController.java` |
| Keys, limits | `configuration/OpenApiConfig.java`, `security/ApiKeyAuthFilter.java`, `security/RateLimitFilter.java`, `utils/Consts.java` |

## What Atlas does that shaped this

All of these were seen on the running copy, except where it says otherwise.

- **It says "success" even when nothing was saved.** The reason is only in the server's own log. So the app looks for the records after every request and never trusts the answer.
- **A request is saved whole or not at all.** One barcode that is taken, or one text that is too long, and none of its records are saved.
- **It doesn't recognise a repeated request.** Work orders and locations sent twice are there twice. Only a barcode stops a second copy. So the app writes down each request before it leaves, and looks for its records before it sends it again. If they aren't there, it waits an hour first.
- **It says which account created a record.** The app uses that to tell its own records from the same ones made by somebody else.
- **Links go by name.** A work order names its asset, an asset names its location, and an unknown name is dropped without a word. So names contain the customer's own ID, like `Van 101 (0101)`, and an asset is left out if its name is already taken in Atlas. For a location that Atlas already has, the approval also covers its number. The app keeps the numbers of the locations and assets it makes. Just before it sends, it looks again whether each name leads to that number, and it compares the numbers when it reads the records back.
- **It stores `&`, `<` and `>` as `&amp;`, `&lt;` and `&gt;`,** and removes anything that looks like web code. The page and the result say how many records have such a sign. A record that would lose text is left out, with the reason.
- **It ignores the date a work order was completed** and stores the time of the import plus ten minutes. So that field stays empty and the real date goes in the description.
- **A correction replaces the record.** Atlas gives it a new number and empties the text fields that aren't sent. According to the source, it also clears the people, teams, vendors, contractors and parts that were set on it there. It can't empty a category, a location or an asset: `Helper.java` and `AssetService.java` only set those when the import names one. If your files have none and Atlas does, the record is left out with that reason, until someone empties the field in Atlas.
- **Without a license it takes no more imports once it has 10 locations, 50 assets or 30 open work orders.** That includes corrections.
- **It allows 100 requests a minute** and doesn't say when to come back. The app waits a minute.

## What the app doesn't do

- It never deletes anything in Atlas. A record that is no longer in the customer's files is only listed. Undo works on the local copy, not on Atlas.
- It can't rule out a second copy completely, because Atlas doesn't recognise a repeated request. The last look at the clock is when the connection is already open. If the computer stops for more than an hour in the instant after that, and the request still goes out later, records can be there twice. The app notices that afterwards. The page then says "Check again" instead of showing the old result as good, and `python -m desk atlas check` names each record too many by its number in Atlas.
- It can't tell its own records from identical ones that came from the same account in another way while a lost request was being waited for. Give it an account of its own, and send to one company from one data folder.
- It leaves a record alone if Atlas already has one with the same barcode, name or title that isn't known to be from this project. If such a record turns up during a delivery, the delivery stops.
- Costs, hours, who did the work and when it was opened go in the text of a work order, because Atlas's import has no field for them. Nobody can add them up there.
- A name is compared with capitals when the app looks for one that is taken. If Atlas has the same name with other capitals, a work order can land on the wrong asset. The result would then name that work order.

## Do the run yourself

Against the stub, which needs nothing: `python -m evals.atlas_run`.

Against a real copy on your own computer: start Atlas 1.9.0 with an empty database, sign up, sign in through `POST /auth/signin`, and put the `accessToken` in `DESK_ATLAS_SESSION`. Then run `python -m evals.atlas_run --url http://127.0.0.1:<port>`. The script refuses any other computer, and a company that already has records. It makes and changes records, so throw the copy away afterwards.
