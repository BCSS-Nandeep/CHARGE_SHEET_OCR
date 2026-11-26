# Running the batch against the live data (read-only)

Scope: reads the files and CCTNS values of **`dopams_cctns_v2`** (the database the DOPAMS application uses) and the file
server; writes result files on the worker machine only. **It never writes to any database** (see "Safety").

## 1. Where to run it

**Not on the application server (dopams-181).** Checked read-only on 2026-11-26: 4 CPU cores, 7 GB RAM (about 6 free), 8 GB free
disk, no GPU, and it runs the production application. OCR would starve the live app and the disk cannot hold the results.

Use a separate worker machine (a spare PC or VM) on the same network:

| Need | Minimum | Why |
|---|---|---|
| CPU | 16+ cores (this PC: 20 cores / 28 threads) | OCR is CPU-bound; no GPU |
| RAM | 16 GB (32 GB comfortable) | each OCR worker holds about 1 GB |
| Disk | 50 GB free | results about 3-5 GB, OCR models and Python packages about 5 GB, scratch |
| Network | `192.168.103.106:5432` (database, read-only) and `192.168.103.106:9000` (file server) | manifest + downloads |
| Software | Python 3.12 and the CHARGE_SHEET_OCR environment (PaddleOCR) | one environment runs both workers |

## 2. Set up

1. Copy the `MERGE_MASTER` folder to the worker machine (it has to be committed or copied first; it is not committed yet).
2. Create the Python environment from `vendor/charge_sheet_ocr/requirements.txt` plus PaddleOCR/PaddlePaddle (the existing
   `CHARGE_SHEET_OCR\.venv` already has everything; the IR code imports fine in it), then
   `pip install -r ocr_batch/requirements.txt` (adds only `psycopg2-binary`). One environment runs both worker types.
3. Copy `.env.batch.example` to `ocr_batch/.env.batch` and fill in (file is git-ignored):
   * `BATCH_PG_*`: a **read-only database role** is strongly preferred. The account used so far (`dopams_bcss`) is a superuser;
     the code opens read-only sessions and checks that they are, but a read-only role makes it impossible to go wrong.
   * `FILE_SERVER_ACCESS_KEY` / `FILE_SERVER_SECRET_KEY`: the same read-only key the DOPAMS backend uses.
   * workers: `doctor` (next step) suggests numbers; about one OCR worker per 6 logical CPUs (4 on this 28-thread test PC), 2 IR workers.
   * on Linux set `CS_WORKER_PYTHON` / `BATCH_IR_PYTHON` to the environment's `bin/python` if it is not found automatically.
4. Launch with `run_batch.ps1` (Windows) or `./run_batch.sh` (Linux), or `python -m ocr_batch ...` directly. Examples below use the latter.

## 3. Check the machine, then a small live pilot (about 10 minutes, still read-only)

```powershell
python -m ocr_batch doctor --deep     # interpreters, OCR engine, disk, CPU/RAM, read-only DB, one real IR + one charge-sheet download
```
`doctor` must say READY. A failing "file download" line with HTTP 403 means the file-server key or signing is wrong (the signing code
has been written from the backend's code but has never been run against the real server).

Then, with a separate data folder so nothing from the pilot mixes with the real run:

```powershell
$env:BATCH_DATA_DIR = "D:\ocr_pilot\data"; $env:BATCH_OUTPUT_DIR = "D:\ocr_pilot\out"
python -m ocr_batch manifest --limit 10      # 10 IR + 10 charge-sheet jobs (read-only SELECTs)
python -m ocr_batch run --ir-workers 2 --cs-workers 2
python -m ocr_batch status ; python -m ocr_batch report
```

Check: jobs reach `done` (not `failed` with "HTTP 403": that means the file-server key or signing is wrong; this signing code
has not yet been run against the real server), `ir_confidence` shows `high` / `medium` for most IRs, and
`output\...\result.json` exists. Delete the pilot folders afterwards: they contain personal data.

## 4. Full run

```powershell
Remove-Item Env:BATCH_DATA_DIR, Env:BATCH_OUTPUT_DIR -ErrorAction SilentlyContinue
python -m ocr_batch manifest                  # queue everything (safe to repeat: finished jobs are never reset)
python -m ocr_batch run                       # leave it running; Ctrl+C stops cleanly
python -m ocr_batch status                    # counts, files/min, hours left
python -m ocr_batch report                    # outcomes, IR confidence levels
python -m ocr_batch retry-failed              # put failed jobs back after fixing the cause
```

* It resumes where it stopped (queue = `data/batch/jobs.db`); a worker that dies or hangs is restarted by the runner and its job retried (3 attempts).
* Run it in a session that survives logout (`Start-Process`, Task Scheduler, or `tmux` on Linux). There is no service wrapper yet.
* Worker logs: `data/batch/logs/<worker>.log` (no document text in them).

## 5. How long (estimates; measured only on a 99-file sample, on this 20-core PC without GPU)

| Work | Measured / extrapolated |
|---|---|
| IR in Word | about 0.4 s per file: **minutes** for all of them |
| IR or charge sheet as PDF with a text layer | seconds per file |
| Scanned page | 80-350 s per page per worker; about **22 s per page overall** with 4 workers |
| Charge sheets, scanned (58% of the sample, about 4-5 pages each) | roughly 21,000 pages for 8,100 files: **about 5-6 days, running day and night** |

The real mix in the database may differ; the first 1-2 hours of the full run give a better estimate (`status` prints it).
Scanned pages are read at 300 DPI (`BATCH_OCR_DPI`): same speed as 200 DPI in the test, slightly higher accuracy. A smaller OCR
model could cut the time; it has not been tested.

## 6. Output and personal data

`output/batch/<ir|cs>/<aa>/<hash>/result.json` (+ `images/` for IR photos): 50-260 KB per file, about 3-5 GB in total.
They contain names, addresses, phone and Aadhaar numbers. Keep the worker machine access-controlled, do not copy results
to shared drives, and delete them when they have been loaded or reviewed. `RETENTION_DAYS` does not apply to this folder.

## 7. Safety: what it does and does not do

* `manifest`, `status`, `report`, `plan`, `doctor`: only SELECT statements, only on `dopams_cctns_v2`, in a session it verifies is
  read-only; any other database is refused. Files are only downloaded (GET) from the file server.
* Writing exists only in `apply` / `apply-schema` (section 8) and is OFF: it needs `--yes` AND `BATCH_ALLOW_DB_WRITES=yes`, a write
  login, and still refuses any database but `dopams_cctns_v2`. Nothing else in the package can write.
* The OCR code of both services is unchanged (the project's integrity test passes); the full suite passed with the layer added
  (517 passed, 4 skipped, 2026-11-26); `tests/batch` has 47 tests (9 of them run the loader on a throwaway PostgreSQL).

## 8. Writing to the database (OFF until you switch it on)

**The schema update** (`ocr_batch/sql/ir54_template_schema.sql`, generated from the IR template by `python -m ocr_batch schema`).
No new schema, nothing dropped or rewritten:
* `ir_db.ir_54_data` gains the form columns it lacked (`crime_id`, `person_id`, `Facts_of_the_Case`, `Date_of_Report`,
  `Investigation_officer`, `Case_Status`, `other_offender_type`) and 59 nullable columns, one per template field that no
  existing column holds, named `<Section>_<Field>` (`Physical_Hair`, `Socio_Living_Status`, `Arrest_Arrested_By`, ...).
  Template fields IR-54 already has (name, father, age, mobile, Aadhaar, ...) are not duplicated.
* `Ir_54_PreviousCases` gains the template's extra columns; 20 new child tables `Ir_54_<Name>` (family members, associates,
  local contacts, modus operandi, shelter, disposal, cases confessed, warrants, sureties, jail stay, new gang, convictions,
  drugs sold, consumers, suppliers, financial history, SIM details, legal support) carry the same 7 header columns as the
  existing child tables (passport, visa ...).
* `Ir_54_OcrReports` (one row per IR file read: provenance, confidence, the full template JSON, the stop-twice guard) and
  `Ir_54_OcrFillAudit` (old and new value of every fill).
* `dopams_app.chargesheet_ocr`: **one row per charge-sheet OCR** (raw text, key fields, every label/value found).
* Checked: parses as PostgreSQL, and runs twice without error on a throwaway PostgreSQL holding empty copies of the live tables
  (`ir_54_data` 40 -> 106 columns). **Not yet run on the real database.** `python -m ocr_batch apply-schema --yes` applies it.

**The loader** (`python -m ocr_batch apply --what ir|cs|images|all [--insert-new] --yes`; `plan` first shows what it would do):
* key: **crime number + police station** finds the crime (the number alone is shared by 3,738 of 8,313 FIR numbers), then the
  **accused** finds the row (5,171 crimes have more than one IR);
* one matching IR-54 row: only EMPTY columns are filled (NULL, blank, `nan`, `N/A`, `-`, `1900-01-01`); the row is locked, checked
  and updated in one statement, so a value a person typed is never overwritten; every fill is logged with its old value;
* several matching rows: nothing written to IR-54, flagged. No row: the report is kept in `Ir_54_OcrReports` for review; a new
  IR-54 row is inserted only with `--insert-new` (`created_by = 'ocr_batch'`);
* child rows (family, associates, previous cases, drugs, passport, social media ...) only when that IR has none of that kind;
* the same file (media id or SHA-256) is never loaded twice; each report is its own transaction;
* **photographs**: uploaded once through the Tomcat file API as `photograph-<case>.<ext>` into
  `uploads/IR_54_Documents/<District>-<PS>-<number>-<year>-<Name>` (your IR-54 documents pattern), recorded in
  `Ir_54_uploaded_documents` only if that IR has no photograph, and in `dopams_app.dopams_uploads` (entity `person`) which the
  profile already lists; a file whose path contains `photograph` is what the profile uses as the face photo.
* switches: `--yes` AND `BATCH_ALLOW_DB_WRITES=yes`; write login `BATCH_WRITE_PG_*` (default = the read login; a role limited to
  the tables above is better); `TOMCAT_FILE_UPLOAD_URL` / `TOMCAT_FILE_API_URL` for photographs.

Tested on a throwaway PostgreSQL only: 39 real sample reports against stand-in "existing" rows: **0 pre-existing values changed**,
1,393 empty cells filled (each audited), second run changed nothing; charge sheets and photographs stored once.

## 9. Not verified / not done

* Never run against the real database or the real Tomcat API. **Check the first photograph by hand**: whether Tomcat stores a file
  at `uploads/IR_54_Documents/<case>/` the way the IR-54 screen expects, and what `viewUrl` it returns, is not verified.
* Reports with no person id (only possible in local test files) get no profile photo row.
* `.doc` (old Word) files and images are skipped; scanned pages with skewed lines can lose characters (see the accuracy notes).

