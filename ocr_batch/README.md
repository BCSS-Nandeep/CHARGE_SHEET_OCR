# ocr_batch: read every IR and charge sheet, both at the same time

A batch layer on top of the two OCR services. **The OCR code (`app/`, `vendor/charge_sheet_ocr/`) is not changed.**
Nothing here writes to the DOPAMS databases: it reads the list of files (read-only SELECTs), downloads the originals,
and writes one `result.json` (plus extracted photos) per file under `output/batch/`. Loading results into the database is a
separate, explicit step that does not exist yet (see "Not done").

```
python -m ocr_batch manifest [--kind ir|cs|all] [--limit N]   queue the files listed in the database (read-only)
python -m ocr_batch add-local --kind ir|cs --dir PATH         queue PDF/DOCX files from a folder (try it without the database)
python -m ocr_batch run [--ir-workers N] [--cs-workers N]     IR and charge-sheet workers run together; resumable
python -m ocr_batch status | report | retry-failed
```

Settings: copy `.env.batch.example` to `.env.batch`.

## How it works

| Piece | What it does |
|---|---|
| `manifest.py` | One job per file the file server reports as accessible, with the CCTNS values of the same crime / person (for cross-checks). |
| `jobs.py` | SQLite queue shared by all workers: atomic claim, retry, stale-job recovery, "same bytes already done" skipping. Safe to stop and start again. |
| `common.py`, `ir_worker.py`, `cs_worker.py` | Worker processes. The type of a file comes from the file's bytes (stored names have no extension). The DB already says IR or charge sheet, so there is no classification step. |
| `ir_rules.py` | **Rule reader** for the 32-section IR template. Plugs in where the local model would, then the existing validator (`app.ir_standard.validator`) drops anything not in the report. DOCX takes well under a second. |
| `irmap.py` | Template -> IR-54 columns and child rows. Copies only what the report says, validates identifiers, keeps the rest. |
| `validate.py` | Aadhaar (Verhoeff) / mobile / PAN / date checks; cross-check against CCTNS; placeholder detection (`nan`, `-`, `1900-01-01`, Excel `9.9E+11`). |
| `runner.py` | Starts the workers, restarts any that die or stop making progress, prints speed and time left. |

Result file (`output/batch/<ir|cs>/<aa>/<hash>/result.json`): raw text, the OCR service's own payload, for IRs the
standard-template JSON, the IR-54 mapping with where each value came from, validation and photos.

## Rules that protect existing data (for when a loader is written)

* The mapper never invents a value; a value that fails validation is not written to its column (kept under `rejected`).
* `Cr_No`, `Police_Station`, `District_Commissionerate` come from CCTNS when it has them (the report's "Police Station"
  on the arrest form is often the arresting station). `ocr_values` keeps what the report itself says.
* A "ditto" address (`--do--`) is not copied.
* Existing IR-54 rows must only be filled where a column is empty (`validate.is_empty`: NULL, blank, `nan`, `N/A`, `-`,
  `1900-01-01`); never overwritten, never deleted.

## Speed (20-core i7-14700, no GPU)

| Work | Measured |
|---|---|
| IR in Word (DOCX), with photo extraction | about 0.4 s per file per worker |
| Scanned page, one worker | about 33-36 s |
| Scanned pages, whole machine | 2 workers about 16.5 s/page, **4 workers about 13 s/page**, 8 workers about 17.8 s/page (memory bound) |
| Text-layer PDF (digital) | seconds per file |

The local vision model is **off** by default for both services (`BATCH_IR_USE_VLM`, `BATCH_CS_USE_VLM`): it needs minutes per page on a CPU.
The vendored charge-sheet `.env` switches it on; the batch overrides that.

## Limits

* Legacy `.doc` files (old binary Word) and image files are reported as `unsupported`; nothing reads them.
* IR PDFs: text layer or OCR, then the same rule reader but without Word's tick/bold marks, so choices are weaker.
* File-server access is implemented from the backend's signing code but has **not been run against the real server**
  (no key was available when this was built).
* Not done: loader into the IR-54 / raw-OCR tables, attaching extracted photos to profiles, and the schema additions
  (`Facts_of_the_Case`, `Date_of_Report`, `Investigation_officer`, `Case_Status`, drug / SIM / bank child tables).
