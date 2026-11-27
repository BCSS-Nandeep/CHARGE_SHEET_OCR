---
name: OCR Auto Pipeline Plan
overview: "Verified against current MERGE_MASTER (2026-11-27): plan is largely IMPLEMENTED in-repo. MinIO memory fetch, stage tracking, discovery dedup, auto-persist, MinIO photo Put, doctor/RUNBOOK/tests are present. Bytes access uses memdoc bridge (intentional deviation) instead of editing OCR Path APIs."
todos:
  - id: minio-client
    content: "Rewrite ocr_batch/fileserver.py as MinIO boto3 client (GetObject→bytes, PutObject+HEAD confirm); map FILE_SERVER_* and MINIO_* config"
    status: completed
  - id: bytes-adapters
    content: "MemoryDoc + fitz proxy (ocr_batch/memdoc.py) — OCR Path APIs intentionally unchanged; functionally complete"
    status: completed
  - id: stage-jobs
    content: "Extend SQLite jobs schema with independent stage statuses and selective retry APIs"
    status: completed
  - id: discovery-dedup
    content: "Update manifest SQL with NOT EXISTS against Ir_54_OcrReports / chargesheet_ocr; prefer resolved_relative_path as MinIO key"
    status: completed
  - id: auto-orchestrate
    content: "Wire workers to auto-call load_ir/load_chargesheet/store_image; MinIO photo upload; remove apply from normal ops"
    status: completed
  - id: config-doctor-tests
    content: "Update .env.batch.example, doctor --deep (HEAD+GetObject), unit/integration tests, RUNBOOK validation plan"
    status: completed
  - id: prod-validation
    content: "Production validation still open — live MinIO GetObject/PutObject + gated DB write of one IR/CS/photo against dopams_cctns_v2"
    status: pending
isProject: false
---

# DOPAMS CCTNS V2 — Automated IR & Charge Sheet Implementation Plan (MinIO-aligned)

## Verification status (repo vs plan) — 2026-11-27

Checked against current `MERGE_MASTER` HEAD (`9845987` and batch layer on tree). Working tree clean except untracked `.cursor/` and analysis md.

| Plan item | Status | Where it landed |
|---|---|---|
| MinIO boto3 GetObject→bytes / Put+HEAD | **DONE** | [`ocr_batch/fileserver.py`](ocr_batch/fileserver.py) |
| Config `FILE_SERVER_*` + `MINIO_*` + upload keys | **DONE** | [`ocr_batch/config.py`](ocr_batch/config.py), [`.env.batch.example`](.env.batch.example) |
| No disk originals (server mode) | **DONE** | [`ocr_batch/common.py`](ocr_batch/common.py) `_fetch` → `get_bytes` |
| Bytes into OCR without rewriting engines | **DONE (deviation)** | [`ocr_batch/memdoc.py`](ocr_batch/memdoc.py) `MemoryDoc` + fitz proxy — OCR `pdf_service` / `ExtractionService` signatures **not** edited (integrity constraint) |
| Stage statuses + selective retry | **DONE** | [`ocr_batch/stages.py`](ocr_batch/stages.py), [`ocr_batch/jobs.py`](ocr_batch/jobs.py), `retry-failed --stage` |
| Manifest NOT EXISTS + MinIO key only | **DONE** | [`ocr_batch/manifest.py`](ocr_batch/manifest.py) |
| Auto-persist in workers | **DONE** | [`ocr_batch/persist.py`](ocr_batch/persist.py) + `BATCH_AUTO_PERSIST` |
| MinIO photo under `uploads/` (+ Tomcat fallback) | **DONE** | [`ocr_batch/apply.py`](ocr_batch/apply.py) `minio_uploader` / `resolve_uploader`; stages split upload vs DB |
| CS OCR-only (no person images) | **DONE** | `stages.applicable` + `cs_worker` |
| Doctor / RUNBOOK / tests | **DONE** | RUNBOOK §0 normal workflow without apply; tests under `tests/batch/test_minio_client.py`, `test_memdoc.py`, `test_persist.py`, `test_stages_and_jobs.py`, `test_auto_pipeline.py`, `test_e2e_minio_to_database.py`, … |
| Live production MinIO + DB validation | **OPEN** | Code/tests present; live credentialed run against production not verified in this check |

**Intentional deviations from original plan wording:**

1. Bytes adapters = `memdoc` bridge, not edits to `app/` / `vendor/` Path APIs.
2. Photo flow split into `images_upload` + `images_db` stages (finer than single `store_image` stage); CLI `apply` still uses combined `store_image`.

**Remaining work (not code gaps — ops validation):** provision OCR read + `uploads/` write keys; run `doctor --deep` on worker host; process one IR + one CS with auto-persist; confirm DOPAMS-BE can open photograph URL.

## ETL MinIO findings (plan drivers)

Analyzed [`D:\Dopams\DOPAMS-ETL-dopams-cctns`](D:\Dopams\DOPAMS-ETL-dopams-cctns). Relevant facts that change the OCR plan:

| Fact | Evidence | Impact on OCR |
|---|---|---|
| Originals now land in **MinIO bucket `files`** at `http://192.168.103.106:9000` (path-style) | V1/V2 `object_store.py`; connectivity report | OCR reads MinIO, not NFS/Tomcat `:8080` |
| ETL no longer writes new downloads to local disk | V2 `main.py` uses `upload_and_confirm`; migration completion report | OCR must not assume local paths |
| `media_unified.resolved_relative_path` **is the MinIO object key** | [`etl3/media/paths.py`](D:\Dopams\DOPAMS-ETL-dopams-cctns\etl3\media\paths.py) lines 7–12, 224–228 | Keep using that column; no new path mapping |
| `VERIFIED_ACCESSIBLE` = MinIO HEAD (local disk fallback only for unmigrated) | `classify_v1/v2_availability` + `_file_accessible` | Manifest filter remains valid and stronger |
| IR keys | `interrogations/interrogationreport/<file_id>.<ext>` | Discovery unchanged |
| CS keys | `chargesheets/<file_id>.<ext>` | Discovery unchanged |
| Credential namespaces are **separate** | ETL `MINIO_*` write (`dopams-etl-write`); DOPAMS-BE/OCR `FILE_SERVER_*` read | OCR uses read key for GetObject; separate write-capable key only for `uploads/` photos |
| DOPAMS-BE already builds URLs as `FILE_SERVER_BASE_URL + relative_path` with default MinIO base | `DOPAMS-BE/src/utils/object-store.ts` | OCR read URL shape already correct |
| IR photographs are expected at MinIO URL `…/files/uploads/IR_54_Documents/…` | `DOPAMS-BE/.../ir54/repository.ts` comments | Prefer **MinIO PutObject** for extracted photos; Tomcat is legacy write path |

**Do not import ETL packages into OCR.** Mirror the boto3 client pattern from ETL `object_store.py` inside `ocr_batch/` (read-focused + optional photo Put).

---

## Existing vs proposed

| Area | Existing (keep) | Proposed change |
|---|---|---|
| Discovery | [`ocr_batch/manifest.py`](ocr_batch/manifest.py) IR/CS SQL on `media_unified` | Prefer `resolved_relative_path` as MinIO key; `NOT EXISTS` against OCR destination tables |
| File access | [`ocr_batch/fileserver.py`](ocr_batch/fileserver.py) manual SigV4 GET → disk file | **boto3 MinIO GetObject → memory bytes**; no `download.bin` |
| OCR engines | IR + vendor CS `ExtractionService` / `ir_rules` | Thin `Path \| bytes` adapters only |
| Person images | [`integrations/person_images/extractor.py`](integrations/person_images/extractor.py) (already bytes) | Independent IR-only stage |
| Photo upload | Tomcat multipart in [`apply.store_image`](ocr_batch/apply.py) | **MinIO PutObject + HEAD confirm** under `uploads/IR_54_Documents/…`; Tomcat fallback only if MinIO write not configured |
| DB write logic | `load_ir` / `load_chargesheet` / `store_image` | Auto-invoke from workers; same SQL/business rules |
| Queue | SQLite [`jobs.py`](ocr_batch/jobs.py) | Stage statuses + selective retry |
| Manual `apply` CLI | Gated writes | Keep for backfill/replay; **not** normal ops |

### Locked design choices

1. **Memory-backed originals** via MinIO `GetObject` into `bytes` (cap `BATCH_MAX_FILE_MB`). Never write originals as ordinary downloaded files. True HTTP Range streaming into OCR is not used (PyMuPDF/Paddle need random access over the full document).
2. **Auto-persist** when `BATCH_AUTO_PERSIST=yes` **and** `BATCH_ALLOW_DB_WRITES=yes`.
3. **Stage state in SQLite `jobs` only** — no new PostgreSQL tables/migrations.
4. **IR photograph upload via MinIO** (primary), key shape `uploads/IR_54_Documents/<case>/photograph-<case>.<ext>`, then existing DB updates to `Ir_54_uploaded_documents` / `dopams_uploads` / `Ir_54_OcrReports.images`.
5. **`result.json` + extracted image artefacts** remain for stage retry — not originals.
6. **No filesystem fallback** for `source_mode=server` jobs (do not open `source_local_path` as a local path). Local mode remains for `add-local` / lab only.

---

## Proposed architecture

```mermaid
flowchart TD
  subgraph etl [ETL already done]
    V1V2[CCTNS V1/V2 downloaders]
    MINIO[(MinIO bucket files)]
    ETL3[ETL3 media_unified classification]
    V1V2 -->|PutObject| MINIO
    MINIO -->|HEAD| ETL3
    ETL3 --> PG[(dopams_cctns_v2.media_unified)]
  end

  subgraph ocr [OCR automated pipeline]
    MAN[manifest NOT EXISTS]
    JOBS[(jobs.db stages)]
    WRK[worker orchestrator]
    GET[MinIO GetObject to bytes]
    OCR[Existing OCR engines]
    PERS[load_ir / load_chargesheet]
    IMG[save_person_images IR only]
    PUT[MinIO PutObject uploads/]
    DBUPD[Ir_54_uploaded_documents + dopams_uploads]
    MAN --> JOBS --> WRK
    WRK --> GET --> OCR --> PERS
    GET --> IMG --> PUT --> DBUPD
  end

  PG --> MAN
  MINIO --> GET
  PUT --> MINIO
  PERS --> IRDB[(ir_db + dopams_app.chargesheet_ocr)]
```

### Intended ops workflow

1. `python -m ocr_batch doctor --deep` — MinIO HEAD + sample GetObject
2. `python -m ocr_batch manifest` — queue eligible, not-yet-persisted docs
3. `python -m ocr_batch run` — fetch→OCR→DB persist→(IR images→MinIO→DB)

No separate `apply` in normal ops.

---

## Direct MinIO access design

### Object identity

- Key = `COALESCE(NULLIF(BTRIM(resolved_relative_path),''), …)` from discovery; **prefer `resolved_relative_path` only** for server jobs once MinIO is canonical.
- Typical IR: `interrogations/interrogationreport/<id>.pdf`
- Typical CS: `chargesheets/<id>.pdf`

### Client module — rewrite [`ocr_batch/fileserver.py`](ocr_batch/fileserver.py)

Mirror ETL patterns from:
- [`cctns-v2/.../object_store.py`](D:\Dopams\DOPAMS-ETL-dopams-cctns\cctns-v2\etl-files\etl_files_media_server\etl_files_media_server\object_store.py)
- [`etl3/media/paths.py`](D:\Dopams\DOPAMS-ETL-dopams-cctns\etl3\media\paths.py) (HEAD semantics)

New API surface:

| Function | Behaviour |
|---|---|
| `get_client()` | boto3 S3 client; `signature_version=s3v4`, `addressing_style=path` |
| `head_object(key)` | `(exists, size)` — never raises |
| `get_object_bytes(key, max_bytes)` | GetObject streaming into memory; SHA-256; raise if over cap; **no disk write** |
| `put_object_bytes(key, data, content_type)` | PutObject then HEAD confirm (ETL `upload_and_confirm` semantics) |
| `detect_kind_bytes(data)` | Magic-byte detect (move off path-based detect) |

Config mapping ([`ocr_batch/config.py`](ocr_batch/config.py) + `.env.batch.example`):

- Endpoint: `MINIO_ENDPOINT_URL` **or** derive from `FILE_SERVER_BASE_URL` (`http://host:9000/files/` → endpoint `http://host:9000`, bucket `files`)
- Bucket: `MINIO_BUCKET` default `files`
- Region: `FILE_SERVER_REGION` / `MINIO_REGION` default `us-east-1`
- **Read** credentials: `FILE_SERVER_ACCESS_KEY/SECRET` (preferred for OCR GetObject) with fallback `MINIO_ACCESS_KEY/SECRET` if explicitly marked read-safe
- **Photo write** credentials: `MINIO_UPLOAD_ACCESS_KEY/SECRET` (or reuse write key scoped to `uploads/*` only) — **never** use ETL full-bucket write key in OCR docs as the default recommendation; provision least-privilege `uploads/` Put+Get

Retain existing manual SigV4 urllib code only as a tested fallback behind a flag if boto3 unavailable; primary path is boto3.

### OCR library adapters (existing engines preserved)

| Module | Change |
|---|---|
| [`app/services/pdf_service.py`](app/services/pdf_service.py) | Accept `Path \| bytes`; `fitz.open(stream=data, filetype="pdf")` |
| Vendor twin pdf_service | Same |
| [`app/ir_standard/docx_markdown.py`](app/ir_standard/docx_markdown.py) | `zipfile.ZipFile(io.BytesIO(data))` |
| IR + CS `ExtractionService.process` | Accept `Path \| bytes` (or temp-less wrapper) |
| Person images | Already bytes — no change |

Document limitation in RUNBOOK: libraries need seekable full-document access → memory buffer is the compliant design vs disk download.

---

## Module-by-module changes

### Reuse as-is (business logic)

- [`ocr_batch/apply.py`](ocr_batch/apply.py) — `load_ir`, `load_chargesheet`, emptiness rules, audit, child-row logic
- [`ocr_batch/irmap.py`](ocr_batch/irmap.py), [`ir_rules`](ocr_batch/ir_rules.py), [`cs_keys.py`](ocr_batch/cs_keys.py), [`validate.py`](ocr_batch/validate.py), [`plan.py`](ocr_batch/plan.py)
- [`integrations/person_images/extractor.py`](integrations/person_images/extractor.py)
- Vendor CS extraction stack under `vendor/charge_sheet_ocr/`

### Modify

| Module | Change |
|---|---|
| `ocr_batch/fileserver.py` | MinIO boto3 client; bytes Get/Put; HEAD |
| `ocr_batch/config.py` | MinIO endpoint/bucket/upload-key mapping; `BATCH_AUTO_PERSIST` |
| `ocr_batch/common.py` | `_fetch` → memory; stage orchestration; no disk original |
| `ocr_batch/jobs.py` | Stage columns + claim/retry-by-stage |
| `ocr_batch/manifest.py` | Key preference + NOT EXISTS dedup |
| `ocr_batch/ir_worker.py` / `cs_worker.py` | Bytes input; auto-persist hooks; IR images independent |
| `ocr_batch/apply.py` `store_image` / `tomcat_upload` | Prefer MinIO Put; keep Tomcat function as fallback |
| `ocr_batch/doctor.py` | MinIO health HEAD bucket + sample GetObject |
| `ocr_batch/__main__.py` / RUNBOOK | Ops workflow without apply; retry-stage commands |
| Pdf/Extraction/docx adapters | Bytes support |

### New (small)

| Piece | Role |
|---|---|
| `ocr_batch/stages.py` (or logic in `common.py`) | Stage enum, transitions, retry predicates |
| `detect_kind_bytes` | Magic detect without path |
| Tests for MinIO client with moto/fake endpoint | Unit coverage without production MinIO |

---

## Database transaction strategy

Unchanged business SQL; orchestration changes only:

- **IR OCR persist**: one transaction per media via existing `load_ir` (fill empty cols + OcrReports + audit + children).
- **CS OCR persist**: insert-only `dopams_app.chargesheet_ocr` `ON CONFLICT DO NOTHING`.
- **Image DB update**: after successful MinIO Put+HEAD; same `Ir_54_uploaded_documents` / `dopams_uploads` / `Ir_54_OcrReports.images` updates as today.
- Failures: rollback that stage’s PG transaction; leave prior successful stages intact; mark stage failed in SQLite for selective retry.
- No new PG tables. Schema SQL apply remains optional ops prerequisite (`apply-schema`) if destinations missing.

---

## Duplicate prevention

| Layer | Mechanism |
|---|---|
| Discovery | `NOT EXISTS (SELECT 1 FROM ir_db."Ir_54_OcrReports" r WHERE r.media_id = m.media_id)` for IR; analogous for `dopams_app.chargesheet_ocr` for CS |
| Queue | Existing `INSERT OR IGNORE` on `media_id` |
| Content | Existing SHA-256 duplicate-of-done |
| Persist IR | Existing media_id / source_sha256 check in `load_ir` |
| Persist CS | `ON CONFLICT DO NOTHING` |
| Photos | Skip if photograph already set; skip duplicate `dopams_uploads` path; MinIO Put may overwrite same key only when intentionally retrying missing DB row (HEAD-exists + DB skip) |

---

## Retry and failure recovery

SQLite stage fields (per job), e.g.:

- `fetch_status`, `ocr_status`, `ocr_persist_status`
- IR only: `images_extract_status`, `images_upload_status`, `images_db_status`
- Overall `status` = derived rollup

Rules:

- OCR success + persist fail → retry persist from `result.json` (no re-GetObject)
- Persist success + image fail → retry extract/upload/db only (re-GetObject only if extract needs original bytes and local `images/` missing)
- CS never enters image stages
- CLI: `retry-failed --stage ocr_persist|images_upload|…`
- Keep `apply --what ir|cs|images` for offline backfill

---

## Deployment and configuration

Update [`.env.batch.example`](.env.batch.example):

```
# MinIO (canonical originals) — align with DOPAMS-BE FILE_SERVER_* read key
FILE_SERVER_BASE_URL=http://192.168.103.106:9000/files/
FILE_SERVER_ACCESS_KEY=
FILE_SERVER_SECRET_KEY=
FILE_SERVER_REGION=us-east-1
# Optional explicit MinIO overrides
# MINIO_ENDPOINT_URL=http://192.168.103.106:9000
# MINIO_BUCKET=files
# Photo upload (least-privilege Put on uploads/*)
# MINIO_UPLOAD_ACCESS_KEY=
# MINIO_UPLOAD_SECRET_KEY=
# Legacy fallback only
# TOMCAT_FILE_UPLOAD_URL=

BATCH_AUTO_PERSIST=yes
BATCH_ALLOW_DB_WRITES=yes   # kill switch; required with AUTO_PERSIST
BATCH_MAX_FILE_MB=60
```

Dependencies: add `boto3` to [`ocr_batch/requirements.txt`](ocr_batch/requirements.txt) (same family as ETL `boto3==1.34.x`).

Prerequisite: ETL3 has classified media as `VERIFIED_ACCESSIBLE` against MinIO (already production-verified in ETL completion report for large backlog).

---

## Testing and production validation

1. **Unit**: MinIO client with mocked boto3; bytes adapters; stage transitions; discovery SQL NOT EXISTS shape.
2. **Integration (lab)**: MinIO test bucket or recorded fixtures; IR PDF/DOCX + CS PDF memory path; auto-persist against disposable PG schema.
3. **Doctor --deep**: `head_bucket`, HEAD one IR + one CS key from live manifest, GetObject bytes + `detect_kind_bytes`, no disk residue under `work/`.
4. **Production validation (read-only first)**: compare OCR GetObject SHA for N sample keys vs ETL-known sizes; then gated write of one IR + one CS + one photo under `uploads/` with HEAD confirm; verify DOPAMS-BE can open `FILE_SERVER_BASE_URL + key`.
5. **Regression**: existing batch/person-image/apply tests updated for bytes path; CS must still never call person images.

---

## Risks and dependencies

| Risk | Mitigation |
|---|---|
| OCR lacks MinIO read credentials (`FILE_SERVER_*` empty) | Fail-fast in doctor; document separate from ETL write key |
| Photo Put denied under `uploads/` | Provision least-privilege upload key; Tomcat fallback until ready |
| Large documents exceed RAM | Enforce `BATCH_MAX_FILE_MB`; fail non-retryable oversize |
| `source_local_path`-only rows (no relative key) | Skip or flag in manifest; do not treat absolute Windows/NFS paths as MinIO keys |
| Unmigrated objects still only on disk | ETL3 may still mark some inaccessible; OCR waits for MinIO — do not reintroduce NFS reads |
| Coupling to ETL code | Copy pattern only; no import of ETL repo |
| BE still writes some photos via Tomcat | OCR MinIO keys under `uploads/` match BE URL contract; validate one photo E2E |

---

## Implementation sequence

1. MinIO client + config + doctor (GetObject to bytes)
2. Bytes adapters for PDF/DOCX/ExtractionService (IR + vendor)
3. Wire `common._fetch` / workers to memory path; delete disk-download path for server mode
4. Stage columns + selective retry
5. Manifest NOT EXISTS + key preference
6. Auto-persist orchestration + MinIO photo Put in `store_image`
7. Config/RUNBOOK/tests + production validation checklist

No code execution in this planning pass. Wait for explicit approval before implementation.
