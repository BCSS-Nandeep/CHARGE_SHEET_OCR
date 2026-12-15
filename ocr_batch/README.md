# ocr_batch: read every IR and charge sheet from MinIO, OCR them, and load the results

A batch layer on top of the two OCR services. **The OCR code (`app/`, `vendor/charge_sheet_ocr/`) is not changed.**
The originals are read from MinIO **straight into memory** (nothing is downloaded to disk); the OCR reads them from that buffer.
Each file ends as one `result.json` (plus extracted photos) under `output/batch/`, and, when automatic loading is switched on, as rows
in the DOPAMS database and a photograph in MinIO under `uploads/`.

```
python -m ocr_batch doctor [--deep]                           check a machine first (interpreters, MinIO, database, memory read-through)
python -m ocr_batch manifest [--kind ir|cs|all] [--limit N]   queue the files not stored yet (read-only database access)
python -m ocr_batch run [--ir-workers N] [--cs-workers N]     fetch -> OCR -> load -> photographs, IR and charge-sheet workers together; resumable
python -m ocr_batch status | report
python -m ocr_batch retry-failed [--kind ir|cs] [--stage S] [--include-pending]   retry only the failed stage
python -m ocr_batch add-local --kind ir|cs --dir PATH         try the pipeline on files you already have (never written to a database)
```

Settings: copy `.env.batch.example` to `.env.batch`. Operation and safety: [`RUNBOOK.md`](RUNBOOK.md).

## How it works

| Piece | What it does |
|---|---|
| `manifest.py` | One job per file the ETL reports as accessible **and not stored yet** (`NOT EXISTS` against `Ir_54_OcrReports` / `chargesheet_ocr`). The source is `media_unified.resolved_relative_path`, which is the MinIO object key; with the CCTNS values of the same crime / person (for cross-checks). |
| `fileserver.py` | The MinIO client. `get_bytes` = GetObject into memory (size cap, SHA-256, retries); `put_bytes` = PutObject + HEAD confirm, only under `uploads/`, never overwrites different content; `head_object` never raises. boto3 (SigV4, path-style), with a built-in read-only fallback. |
| `memdoc.py` | Lets the unchanged OCR code read a document that only exists in memory (`MemoryDoc`), by standing in for PyMuPDF's `fitz.open` inside the one OCR module that opens PDFs. |
| `jobs.py`, `stages.py` | SQLite queue shared by all workers: atomic claim, retry, stale-job recovery, "same bytes already done" skipping, **one status per stage** (`fetch`, `ocr`, `ocr_persist`, `images_extract`, `images_upload`, `images_db`) and selective retry. |
| `common.py`, `ir_worker.py`, `cs_worker.py` | Worker processes. The type of a file comes from its bytes. A job resumes at its first unfinished stage, so a failed database step never re-reads or re-OCRs the file. |
| `persist.py`, `apply.py` | The loader. `apply.py` holds the rules (unchanged); `persist.py` runs them inside the workers with a long-lived write connection, the double switch, and an honest done / skipped / failed per stage. |
| `ir_rules.py` | **Rule reader** for the 32-section IR template. Plugs in where the local model would, then the existing validator (`app.ir_standard.validator`) drops anything not in the report. DOCX takes well under a second. |
| `irmap.py` | Template -> IR-54 columns and child rows. Copies only what the report says, validates identifiers, keeps the rest. |
| `validate.py` | Aadhaar (Verhoeff) / mobile / PAN / date checks; cross-check against CCTNS; placeholder detection (`nan`, `-`, `1900-01-01`, Excel `9.9E+11`). |
| `runner.py` | Starts the workers, restarts any that die or stop making progress, prints speed, time left and which stage failures are in. |

Result file (`output/batch/<ir|cs>/<aa>/<hash>/result.json`): raw text, the OCR service's own payload, for IRs the
standard-template JSON, the IR-54 mapping with where each value came from, validation and photos. It is what a stage retry loads
from, so a retry never fetches the original again.

## Rules that protect existing data

* The mapper never invents a value; a value that fails validation is not written to its column (kept under `rejected`).
* `Cr_No`, `Police_Station`, `District_Commissionerate` come from CCTNS when it has them (the report's "Police Station"
  on the arrest form is often the arresting station). `ocr_values` keeps what the report itself says.
* A "ditto" address (`--do--`) is not copied.
* Existing IR-54 rows are only filled where a column is empty (`validate.is_empty`: NULL, blank, `nan`, `N/A`, `-`,
  `1900-01-01`); never overwritten, never deleted. An existing photograph is never replaced.
* Writing needs two switches (`BATCH_AUTO_PERSIST` and the kill switch `BATCH_ALLOW_DB_WRITES=yes`), only `dopams_cctns_v2`, and never
  for files added with `add-local`.

## Speed (20-core i7-14700, no GPU)

| Work | Measured |
|---|---|
| IR in Word (DOCX), with photo extraction | about 0.4 s per file per worker |
| Scanned page, one worker | about 33-36 s |
| Scanned pages, whole machine | 2 workers about 16.5 s/page, **4 workers about 13 s/page**, 8 workers about 17.8 s/page (memory bound) |
| Text-layer PDF (digital) | seconds per file |

(Measured before the move from downloading files to reading them from memory.) The local vision model is **off** by default for both
services (`BATCH_IR_USE_VLM`, `BATCH_CS_USE_VLM`): it needs minutes per page on a CPU. The vendored charge-sheet `.env` switches it on;
the batch overrides that.

OCR languages default to ``en,hi,te`` (English / Hindi / Telugu): each code is a separate Paddle pass, then boxes are
merged by confidence. Pages that look handwritten get a ``LIKELY_HANDWRITING`` extraction warning for review.
Override with ``OCR_LANG`` (e.g. ``en`` only for speed).

On **dopams-etl**, point workers at the GPU microservice instead of a local Paddle install:

```
OCR_REMOTE_URL=http://192.168.103.10:8780
OCR_SERVICE_TOKEN=<same as gpu_ocr>
```

See ``gpu_ocr/README.md``. ``python -m ocr_batch doctor`` reports remote vs local and pings ``/health``.

## Limits

* Legacy `.doc` files (old binary Word), image files and Word charge sheets are reported as `unsupported`; nothing reads them.
* IR PDFs: text layer or OCR, then the same rule reader but without Word's tick/bold marks, so choices are weaker.
* A document is held in memory while it is read (`BATCH_MAX_FILE_MB`, default 60); the PDF and OCR libraries need the whole document,
  so a streaming read is not possible, but nothing is written to disk.
* The MinIO client is verified against an S3 emulator, **not yet against the production server**; and the first stored photograph
  must be checked by hand (see `RUNBOOK.md`, section 9).
