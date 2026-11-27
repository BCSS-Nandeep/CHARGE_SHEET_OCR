# Running the batch against the live data

Scope: reads the files and CCTNS values of **`dopams_cctns_v2`** (the database the DOPAMS application uses) and the originals in
**MinIO**, runs the OCR, and (when switched on) loads each result into the database and stores the IR photographs in MinIO under
`uploads/`. **The originals are never written to disk**: each one is read from MinIO straight into memory and the OCR reads it from
there. Everything that writes is OFF until you switch it on (see "Safety").

## 0. The normal workflow

```powershell
python -m ocr_batch doctor --deep      # interpreters, OCR engine, MinIO (HEAD bucket + one real GetObject), database, disk, memory read-through
python -m ocr_batch manifest           # queue the files that are not stored yet (read-only SELECTs)
python -m ocr_batch run                # fetch -> OCR -> load into the database -> IR photographs to MinIO -> record. Resumable.
```

No separate `apply` step is needed. `apply` still exists for a backfill or a replay of `result.json` files (section 8).

## 1. Where to run it

**Not on the application server (dopams-181).** Checked read-only on 2026-11-26: 4 CPU cores, 7 GB RAM (about 6 free), 8 GB free
disk, no GPU, and it runs the production application. OCR would starve the live app and the disk cannot hold the results.

Use a separate worker machine (a spare PC or VM) on the same network:

| Need | Minimum | Why |
|---|---|---|
| CPU | 16+ cores (this PC: 20 cores / 28 threads) | OCR is CPU-bound; no GPU |
| RAM | 16 GB (32 GB comfortable) | each OCR worker holds about 1 GB, plus the document it is reading (at most `BATCH_MAX_FILE_MB`) |
| Disk | 50 GB free | results about 3-5 GB, OCR models and Python packages about 5 GB. **Not for originals.** |
| Network | `192.168.103.106:5432` (database) and `192.168.103.106:9000` (MinIO) | manifest, GetObject, PutObject of photographs |
| Software | Python 3.12 and the CHARGE_SHEET_OCR environment (PaddleOCR) | one environment runs both workers |

## 2. Set up

1. Copy the `MERGE_MASTER` folder to the worker machine.
2. Create the Python environment from `vendor/charge_sheet_ocr/requirements.txt` plus PaddleOCR/PaddlePaddle (the existing
   `CHARGE_SHEET_OCR\.venv` already has everything; the IR code imports fine in it), then
   `pip install -r ocr_batch/requirements.txt` (adds `psycopg2-binary` and **`boto3`**; install it in the environment of BOTH workers,
   which is the same one by default). `doctor` checks each interpreter.
3. Copy `.env.batch.example` to `ocr_batch/.env.batch` and fill in (file is git-ignored):
   * `BATCH_PG_*`: a **read-only database role** is strongly preferred (the manifest only reads).
   * `FILE_SERVER_BASE_URL` / `FILE_SERVER_ACCESS_KEY` / `FILE_SERVER_SECRET_KEY`: the **read** key the DOPAMS backend uses. The
     endpoint and bucket are taken from the URL (`http://host:9000/files/` -> `http://host:9000`, bucket `files`); override with
     `MINIO_ENDPOINT_URL` / `MINIO_BUCKET`. **Do not use the ETL's write key for reading**; it is ignored unless you also set
     `MINIO_KEY_IS_READ_ONLY=yes` for a key that really is read-only.
   * for automatic loading (section 4): `BATCH_AUTO_PERSIST=yes`, `BATCH_ALLOW_DB_WRITES=yes`, a write login `BATCH_WRITE_PG_*`, and
     a **separate** MinIO key for photographs, `MINIO_UPLOAD_ACCESS_KEY` / `MINIO_UPLOAD_SECRET_KEY`, provisioned with
     PutObject + GetObject on `uploads/*` only (least privilege). Until it is set the legacy Tomcat file API
     (`TOMCAT_FILE_UPLOAD_URL`) is used for photographs, if configured.
   * workers: `doctor` suggests numbers; about one OCR worker per 6 logical CPUs (4 on this 28-thread test PC), 2 IR workers.
   * on Linux set `CS_WORKER_PYTHON` / `BATCH_IR_PYTHON` to the environment's `bin/python` if it is not found automatically.
4. Launch with `run_batch.ps1` (Windows) or `./run_batch.sh` (Linux), or `python -m ocr_batch ...` directly.

## 3. Check the machine, then a small live pilot (about 10 minutes)

```powershell
python -m ocr_batch doctor --deep
```
`doctor` must say READY. `--deep` takes one real IR and one real charge sheet from the manifest, does HEAD + GetObject into memory, tells
you the file type it found in the bytes, and proves nothing was written under the work folder ("no original on disk").
Reading: `[WARN] MinIO bucket: HEAD bucket is not allowed` only means the read key has no ListBucket right; if the file reads below
are `ok` it is fine. A `403` on a file read means the wrong read key.

Then, with a separate data folder so nothing from the pilot mixes with the real run (and with automatic loading still OFF):

```powershell
$env:BATCH_DATA_DIR = "D:\ocr_pilot\data"; $env:BATCH_OUTPUT_DIR = "D:\ocr_pilot\out"
python -m ocr_batch manifest --limit 10      # 10 IR + 10 charge-sheet jobs
python -m ocr_batch run --ir-workers 2 --cs-workers 2
python -m ocr_batch status ; python -m ocr_batch report
```

Check: jobs reach `done`, `ir_confidence` shows `high` / `medium` for most IRs, and `output\...\result.json` exists. Delete the pilot
folders afterwards: they contain personal data.

## 4. Full run, with automatic loading

```powershell
Remove-Item Env:BATCH_DATA_DIR, Env:BATCH_OUTPUT_DIR -ErrorAction SilentlyContinue
python -m ocr_batch manifest                  # queue what is not stored yet (safe to repeat: finished jobs are never reset)
python -m ocr_batch run                       # leave it running; Ctrl+C stops cleanly
python -m ocr_batch status                    # counts, files/min, hours left, and which STAGE any failures are in
python -m ocr_batch report                    # outcomes, per-stage counts, what the loader did, photographs, IR confidence levels
```

What a worker does with one file, each step recorded on its own in `data/batch/jobs.db`:

| Stage | What | Applies to |
|---|---|---|
| `fetch` | GetObject of the key `media_unified.resolved_relative_path` into memory (`BATCH_MAX_FILE_MB` cap, SHA-256 on the way) | both |
| `ocr` | the OCR code reads the memory buffer; `result.json` is written atomically | both |
| `images_extract` | the person photographs (faces only) are cut out of the same buffer into `images/` | IR |
| `ocr_persist` | `load_ir` / `load_chargesheet` (the rules in section 8) | both, with auto-persist |
| `images_upload` | PutObject of the photograph under `uploads/IR_54_Documents/<case>/` + HEAD to confirm | IR, with auto-persist |
| `images_db` | the IR-54 documents row, the profile row, the report's `images` entry | IR, with auto-persist |

* **Auto-persist needs BOTH `BATCH_AUTO_PERSIST=yes` and `BATCH_ALLOW_DB_WRITES=yes`.** The second is the kill switch: remove it and
  the next file a worker finishes is no longer written. Files added with `add-local` are never written to any database.
* Files already stored (`ir_db."Ir_54_OcrReports"`, `dopams_app.chargesheet_ocr`) are left out by `manifest` (`NOT EXISTS`), so
  re-running it never queues them. If those tables do not exist yet (schema update not applied) or the read login cannot SELECT them,
  `manifest` says so and queues everything; the loader still never stores a file twice (media id and SHA-256 are unique).
* A row of `media_unified` that has only a local disk path (no `resolved_relative_path`) is **not queued**: that file is not in MinIO.
* It resumes where it stopped (queue = `data/batch/jobs.db`, upgraded in place if it was made by an older version). A worker that
  dies or hangs is restarted by the runner and its job retried (3 attempts).
* Run it in a session that survives logout (`Start-Process`, Task Scheduler, or `tmux` on Linux). There is no service wrapper yet.
* Worker logs: `data/batch/logs/<worker>.log` (no document text in them).

### Retrying one stage

A job that is claimed again continues at its first unfinished stage: if only the database step failed, the original is **not fetched
again and not OCR-ed again**; the loader runs from `result.json`. When the cause is fixed:

```powershell
python -m ocr_batch retry-failed --stage ocr_persist      # database was down / write login wrong: only loading runs again
python -m ocr_batch retry-failed --stage images_upload    # upload key fixed: only the photographs are uploaded (loading is not repeated)
python -m ocr_batch retry-failed --stage ocr_persist --include-pending   # also results made while auto-persist was still off
python -m ocr_batch retry-failed                          # everything failed; only the failed stages run again
python -m ocr_batch retry-failed --stage ocr              # the whole file again
```
Stage names: `fetch`, `ocr`, `ocr_persist`, `images_extract`, `images_upload`, `images_db`. Retrying a stage also redoes the stages
that depend on it (`ocr_persist` -> the photograph stages). `images_*` apply to interrogation reports only.

A database that stays down uses up each job's 3 attempts within minutes and leaves it `failed` at `ocr_persist`; nothing is lost
(the OCR result is kept), run `retry-failed --stage ocr_persist` when it is back.

## 5. How long (estimates; measured only on a 99-file sample, on this 20-core PC without GPU)

| Work | Measured / extrapolated |
|---|---|
| IR in Word | about 0.4 s per file: **minutes** for all of them |
| IR or charge sheet as PDF with a text layer | seconds per file |
| Scanned page | 80-350 s per page per worker; about **22 s per page overall** with 4 workers |
| Charge sheets, scanned (58% of the sample, about 4-5 pages each) | roughly 21,000 pages for 8,100 files: **about 5-6 days, running day and night** |

The real mix in the database may differ; the first 1-2 hours of the full run give a better estimate (`status` prints it).
Scanned pages are read at 300 DPI (`BATCH_OCR_DPI`): same speed as 200 DPI in the test, slightly higher accuracy. The fetch and the
photograph upload add well under a second per file on a LAN. (Not re-measured after the move from downloading to reading from memory.)

## 6. Output and personal data

`output/batch/<ir|cs>/<aa>/<hash>/result.json` (+ `images/` for IR photos, + `stage_state.json` while a photograph upload is in
progress): 50-260 KB per file, about 3-5 GB in total. **No original document is ever stored here or anywhere on the worker's disk.**
The results contain names, addresses, phone and Aadhaar numbers. Keep the worker machine access-controlled, do not copy results to
shared drives, and delete them when they have been loaded or reviewed. `RETENTION_DAYS` does not apply to this folder.

## 7. Safety: what it does and does not do

* `manifest`, `status`, `report`, `plan`, `doctor`: only SELECT statements, only on `dopams_cctns_v2`, in a session it verifies is
  read-only; any other database is refused. MinIO is only read (GetObject / HEAD).
* The OCR code of both services is unchanged (`python scripts/verify_integrity.py` passes). Reading from memory is done by
  `ocr_batch/memdoc.py`, which stands in for PyMuPDF's `fitz.open` inside the one OCR module that opens PDFs; `doctor` runs the real
  PDF service on an in-memory document in both worker interpreters, so a change to the OCR code that breaks it is caught before a run.
  The optional Docling assist (it would save a temp copy of a page) is forced off in the workers.
* Writing to the database exists only in the loader (`ocr_batch/apply.py`): from the workers with `BATCH_AUTO_PERSIST=yes` AND
  `BATCH_ALLOW_DB_WRITES=yes`, or by hand with `apply ... --yes` (which also needs `BATCH_ALLOW_DB_WRITES=yes`). It needs a write
  login and still refuses any database but `dopams_cctns_v2`.
* Writing to MinIO is only PutObject of IR photographs, only under `uploads/`, only with `MINIO_UPLOAD_*`; an existing object with
  different content is never overwritten; the originals' folders cannot be written (the code refuses any other key).
* Tests: `tests/batch` (about 175 tests) run the loader on a throwaway PostgreSQL and the MinIO client against an S3 emulator;
  one end-to-end test runs manifest -> MinIO -> OCR -> database -> photograph back to MinIO on those throwaway services.

## 8. Writing to the database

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
  It must be applied before automatic loading is switched on (otherwise `ocr_persist` fails with "relation does not exist").

**The loader** (used by the workers, and by `python -m ocr_batch apply --what ir|cs|images|all [--insert-new] --yes` for a backfill; `plan` first shows what it would do):
* key: **crime number + police station** finds the crime (the number alone is shared by 3,738 of 8,313 FIR numbers), then the
  **accused** finds the row (5,171 crimes have more than one IR);
* one matching IR-54 row: only EMPTY columns are filled (NULL, blank, `nan`, `N/A`, `-`, `1900-01-01`); the row is locked, checked
  and updated in one statement, so a value a person typed is never overwritten; every fill is logged with its old value;
* several matching rows: nothing written to IR-54, flagged. No row: the report is kept in `Ir_54_OcrReports` for review; a new
  IR-54 row is inserted only with `apply --insert-new` (the automatic pipeline never inserts rows; `created_by = 'ocr_batch'` when it is used);
* child rows (family, associates, previous cases, drugs, passport, social media ...) only when that IR has none of that kind;
* the same file (media id or SHA-256) is never loaded twice; each report is its own transaction;
* **photographs**: stored once as `photograph-<case>.<ext>` under `uploads/IR_54_Documents/<District>-<PS>-<number>-<year>-<Name>/`
  (your IR-54 documents pattern): **in MinIO with PutObject + a confirming HEAD** when `MINIO_UPLOAD_*` is set, otherwise (legacy)
  through the Tomcat file API. It is recorded in `Ir_54_uploaded_documents` only if that IR has no photograph yet (a photograph that
  appeared meanwhile is never replaced), and in `dopams_app.dopams_uploads` (entity `person`), which the profile already lists; a file
  whose path contains `photograph` is what the profile uses as the face photo. For MinIO, `dopams_uploads.file_path` is the object key
  (`uploads/IR_54_Documents/...`, relative like every other file) and `file_url` is `FILE_SERVER_BASE_URL` + the key, percent-encoded.
* switches: `BATCH_AUTO_PERSIST` + `BATCH_ALLOW_DB_WRITES=yes` (workers); `--yes` + `BATCH_ALLOW_DB_WRITES=yes` (apply); write login
  `BATCH_WRITE_PG_*` (default = the read login; a role limited to the tables above is better).

Tested on a throwaway PostgreSQL only: 39 real sample reports against stand-in "existing" rows: **0 pre-existing values changed**,
1,393 empty cells filled (each audited), second run changed nothing; charge sheets and photographs stored once.

## 9. First production validation (do this once, in this order)

Prerequisite: ETL3 has classified the media as `VERIFIED_ACCESSIBLE` against MinIO (the manifest only lists those).

1. **Read only.** `doctor --deep`: every line `ok`. For the two sample files it shows the HEAD size and the size read; compare a few keys
   with what the ETL recorded (`media_unified` size / the ETL report). Then a pilot (section 3) with automatic loading OFF.
2. **Schema.** Review `python -m ocr_batch schema`, then `apply-schema --yes` (needs the kill switch). Check the new tables exist.
3. **One of each, gated.** With a separate data folder, queue ONE IR whose accused already has an IR-54 row, ONE IR without a photograph in
   its documents, and ONE charge sheet (`manifest --limit 1` per kind, or add rows by hand), switch on `BATCH_AUTO_PERSIST` +
   `BATCH_ALLOW_DB_WRITES=yes`, `run`, then `report`. Check: the `Ir_54_OcrReports` / `chargesheet_ocr` row, the audit rows (old value of every
   fill), and that **no value a person typed changed**.
4. **The photograph.** Confirm the object exists at `<bucket>/uploads/IR_54_Documents/<case>/photograph-<case>.<ext>`, that the backend
   opens `FILE_SERVER_BASE_URL + <that key>`, and that the person's profile shows it. If the profile expects a different `file_path` shape in
   `dopams_uploads`, stop here and change `apply.record_image` before loading more.
5. Then the full run. Re-run `manifest` afterwards: it should queue (almost) nothing.

## 10. Not verified / not done

* **Never run against the real MinIO, the real database or the real Tomcat API.** The MinIO client (boto3, SigV4, path-style) is tested
  against an S3 emulator, not against the production server. Run `doctor --deep` first; a `403` on a file read means the wrong read key.
* **Check the first photograph by hand** (the plan's own validation step): that the DOPAMS backend opens `FILE_SERVER_BASE_URL + key` for a
  photograph stored under `uploads/IR_54_Documents/<case>/`, and that the profile page accepts the object key in
  `dopams_uploads.file_path` where the Tomcat flow stored a `viewUrl`. The backend source was not available when this was written.
* The `MINIO_UPLOAD_*` policy (PutObject + GetObject on `uploads/*`) has to be created in MinIO by whoever administers it.
* Reports with no person id (only possible in local test files) get no profile photo row.
* `.doc` (old Word) files and images are skipped; scanned pages with skewed lines can lose characters (see the accuracy notes).
  Charge sheets that are Word files are reported `unsupported` (the charge-sheet OCR reads PDFs only).
