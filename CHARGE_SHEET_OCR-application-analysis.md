# CHARGE_SHEET_OCR — Application Analysis

**Audit type:** Evidence-based functional and technical review (read-only)  
**Repository / workspace folder:** `CHARGE_SHEET_OCR`  
**Provenance (from `unified/provenance.json`):**

| Component | Role | Branch | Commit |
| --- | --- | --- | --- |
| Host `app/` + `integrations/` | Interrogation-report (IR) extractor | `IR_OCR` | `004a1eef…` |
| `vendor/charge_sheet_ocr/` | Charge-sheet extractor snapshot (separate process) | `main` | `e6d6dd6c…` |

**Runtime product names:**

- Host FastAPI title / `APP_NAME`: *Interrogation Report Extraction Service* (`app/config.py`, `app/main.py`)
- Package docstring still says *Charge Sheet PDF Extraction…* (`app/__init__.py`) — naming drift vs runtime
- Unified layer: dual charge-sheet + IR gateway (`unified/`)
- Batch: DOPAMS offline OCR queue (`ocr_batch/`)

**Schemas:**

| Schema | Version | Location |
| --- | --- | --- |
| Field-list extraction payload | `2.0.0` | `app/schemas/charge_sheet.py` (`SCHEMA_VERSION`) |
| Standard IR template | sections `0`–`32` (33 section specs) | `app/ir_standard/schema.py` (`SECTIONS`) |
| Person-images combined export | `report_result` `1.0.0` | `integrations/person_images/report_result.schema.json` |
| Unified combined export | `report_result` `2.0.0` | `unified/report_result.schema.json` |

**Date of this audit:** 26 November 2026  
**Method:** Code, config, launchers, tests, and route/UI wiring were read. No application source was modified. The live OCR engines, VLM server, DOPAMS PostgreSQL, and file server were **not** exercised in this audit session; runtime-dependent claims are marked **Unverified**.

| Status | Meaning |
| --- | --- |
| **Implemented** | End-to-end code path exists; wiring confirmed |
| **Partially Implemented** | Pieces exist; complete intended workflow is incomplete |
| **Unverified** | Code suggests behavior; insufficient runtime evidence here |
| **Unused** | Exists; no active UI/caller identified |
| **Broken** | Identifiable failure in the flow |
| **Placeholder** | Stub / intentional non-implementation |

Naming, comments, and READMEs were cross-checked against code and are **not** treated as proof by themselves.

---

## Executive Summary

**What it is.** This workspace is a **local-first police-document OCR / extraction platform**. Despite the folder name `CHARGE_SHEET_OCR`, the **host application** (`app/`) is an **Interrogation Report (IR)** extraction service. A **vendored, unmodified charge-sheet OCR** lives under `vendor/charge_sheet_ocr/` and is used as a **separate worker**. Optional layers add person-face image extraction, a unified dual-document UI, and a batch pipeline against the DOPAMS database.

**Who uses it.** Operators who upload IR/charge-sheet PDFs or DOCX (and in unified mode, images); reviewers who correct and verify fields; admins who delete documents; batch operators who queue bulk OCR from DOPAMS. Target environment: **confidential, offline/air-gapped-capable** deployments (default bind `127.0.0.1`, `OFFLINE_MODE=true`).

**Problem solved.** Manually typing structured data from CCTNS / MO Criminal Database Part-II interrogation reports (and charge sheets) into systems is slow and error-prone. The app extracts **labels and values as printed**, supports human correction/verification, optionally maps IRs onto a fixed multi-section standard template via a **local VLM**, and can feed results toward DOPAMS-oriented storage (batch apply).

**Major capabilities.**

1. Upload PDF/DOCX → hybrid OCR/layout pipeline → editable field list (schema 2.0.0)  
2. Optional standard-template IR (VLM → sections 0–32 → JSON/DOCX)  
3. Human review: correct fields, verify with notes, correction history, reprocess  
4. Optional person-image extraction (YuNet faces) on IR documents  
5. Unified gateway: classify charge sheet vs IR → route to correct extractor  
6. Batch CLI: manifest from DOPAMS PG → download → OCR workers → optional DB apply  

**Major workflows.** Interactive upload/review (three launch modes); standard-IR VLM path; unified classify-and-route; batch manifest/run/apply.

**Key integrations.** PyMuPDF, PaddleOCR/Tesseract, PP-Structure, optional Docling & PaddleOCR-VL, local OpenAI-compatible VLM HTTP, OpenCV+YuNet, SQLite (and optional PostgreSQL for the app), DOPAMS PostgreSQL + S3-style file server + Tomcat (batch only).

**Maturity.** Core IR upload → extract → review → verify is **Implemented** with substantial tests. Unified and person-images layers are **Implemented** as alternate entry points. Batch OCR queue is **Implemented**; live DOPAMS write-back and file-server paths are **Unverified** against production systems in this audit. Docling/VL assists are **Partially Implemented** (run but do not rebuild fields). Several APIs have **no UI**. Root README still describes plain IR_OCR only and omits unified/batch.

**Major gaps / risks.**

- Product/folder naming mismatch (CHARGE_SHEET_OCR folder hosts IR app)  
- Auth off by default → verify unavailable; easy to run “wrong” entry point  
- Docling markdown and VL text not merged into field extraction  
- Template `mapping_json` stored but unused at extract time  
- No UI for delete, history filters/pagination, standard.docx download  
- Person-image `output/` not cleared on document DELETE  
- Batch README stale vs implemented `apply` / `apply-schema`  
- Batch ↔ live DOPAMS/Tomcat not verified here  

---

## 1. Application Overview

### 1.1 Overall purpose

A **local FastAPI + HTML UI** stack that:

1. Accepts interrogation-report (and, via unified/vendor, charge-sheet) documents  
2. Extracts structured fields without inventing content  
3. Lets humans correct and verify results  
4. Optionally maps IRs to a fixed standard template with a local vision-language model  
5. Optionally extracts face-bearing images from IR files  
6. Optionally batch-processes many DOPAMS-linked documents offline  

### 1.2 Main problem solved

Police / CCTNS workflows need machine-readable fields from paper or digital **interrogation reports** and **charge sheets**. Manual data entry is costly. This system automates extraction while keeping data **on-host** (offline network guard by default; no cloud AI by default).

### 1.3 Likely target users

| Actor | Evidence |
| --- | --- |
| Document operator / scanner | Upload, reprocess, field corrections (`require_role("operator")`) |
| Reviewer | Mark verified with notes (`require_role("reviewer")`) |
| Admin | Delete documents (`require_role("admin")`) |
| Viewer | Read-only API access (`require_role("viewer")`) |
| Batch / integration operator | `ocr_batch` CLI, DOPAMS DB flags |
| Developer / evaluator | `evaluation/`, `scripts/`, pytest suites |

### 1.4 Major workflows and capabilities

| Workflow | Entry | Outcome |
| --- | --- | --- |
| IR interactive extract | `run.ps1` → `app.main:app` | Fields in UI + API |
| IR + person images | `run_integrated.ps1` | Fields + Person Images tab + `report_result` |
| Unified CS + IR | `run_unified.ps1` | Classify → route → combined report |
| Standard-template IR | `IR_STANDARD_ENABLED` + local VLM | Standard JSON / DOCX |
| Batch OCR | `run_batch.ps1` / `python -m ocr_batch` | `result.json` (+ optional DB apply) |
| Offline evaluation | `scripts/evaluate*.py` | Accuracy / variant reports |

---

## 2. Architecture / Technology Overview

### 2.1 Stack

| Layer | Technology | Evidence |
| --- | --- | --- |
| API / UI host | FastAPI, Jinja2, vanilla JS | `app/main.py`, `app/templates/`, `app/static/js/app.js` |
| ORM / DB | SQLAlchemy; default SQLite `data/ir_reports.db` | `app/db.py`, `app/models.py`, `.env.example` |
| PDF / DOCX | PyMuPDF, pdfplumber, python-docx | `requirements.txt`, `pdf_service`, `docx_service` |
| OCR | PaddleOCR (preferred), Tesseract fallback | `ocr_service.py`, commented deps in `requirements.txt` |
| Layout / tables | PP-Structure | `structure_service.py` |
| Optional assist | Docling, PaddleOCR-VL | `docling_service.py`, `vl_service.py` |
| Standard IR | Local OpenAI-compatible VLM HTTP | `ir_standard/vlm_client.py` |
| Person images | OpenCV + YuNet ONNX | `integrations/person_images/` |
| Unified | ASGI gateway + CS worker process | `unified/gateway.py`, `adapters/worker.py` |
| Batch | CLI + SQLite jobs + PostgreSQL / file server | `ocr_batch/` |

### 2.2 Launch modes (four entry points)

```text
run.ps1              → app.main:app                         (IR only)
run_integrated.ps1   → integrations.person_images.app       (IR + faces)
run_unified.ps1      → unified.app:app                      (IR + CS worker + faces + classify)
run_batch.ps1/.sh    → python -m ocr_batch …                (no HTTP UI)
```

**Evidence:** launch scripts at repo root; `app/` does **not** import `unified`, `ocr_batch`, or `integrations` (attach/gateway pattern only).

### 2.3 High-level architecture

```mermaid
flowchart TD
    USER[Operator / Reviewer]
    UI[HTML UI + app.js]
    UNI[unified gateway]
    IR[app.main FastAPI - IR host]
    CS[vendor/charge_sheet_ocr worker]
    PI[person_images integration]
    EXT[ExtractionService hybrid OCR]
    VLM[Local VLM HTTP]
    DB[(SQLite / optional PG)]
    FS[Upload dir + output/]
    BATCH[ocr_batch CLI]
    DOPAMS[(DOPAMS PostgreSQL)]
    FILES[File server S3 SigV4]

    USER --> UI
    UI --> IR
    USER --> UNI
    UNI --> IR
    UNI --> CS
    UNI --> PI
    IR --> EXT
    EXT --> DB
    EXT --> FS
    EXT -.-> VLM
    PI --> FS
    BATCH --> EXT
    BATCH --> CS
    BATCH --> DOPAMS
    BATCH --> FILES
```

---

## 3. Module Inventory

| Module | Path | Purpose | Wired how |
| --- | --- | --- | --- |
| Host IR API + UI | `app/` | Upload, process, review IR docs | Primary ASGI app |
| API routes | `app/api/` | REST endpoints | Included in `create_app` |
| Extraction pipeline | `app/services/` | OCR, layout, fields, IR standard | Called by `processing_service` |
| IR standard package | `app/ir_standard/` | 33-section schema, VLM map, DOCX | Via `IrStandardService` when enabled |
| Security | `app/security/` | API keys, upload validation, offline socket guard | Middleware / Depends |
| Repositories | `app/repositories/` | Documents, results, templates | Routes + processing |
| UI templates / static | `app/templates/`, `app/static/` | Upload, history, results | Served by FastAPI |
| Person images | `integrations/person_images/` | Face crops + report_result | `attach(app)` or unified |
| Unified gateway | `unified/` | Dual-doc classify/route/UI | Alternate ASGI entry |
| Vendored CS OCR | `vendor/charge_sheet_ocr/` | Charge-sheet extractor | Worker process / batch CS |
| Batch OCR | `ocr_batch/` | DOPAMS queue + workers + apply | Standalone CLI |
| Evaluation | `evaluation/`, `scripts/` | Metrics, VLM smoke, integrity | Offline tools |
| Tests | `tests/` | API, IR, batch, unified, person_images | pytest |
| Docs | `docs/`, READMEs | Architecture / security / accuracy | Documentation only |

---

## 4. Feature Inventory

| Feature | UI Location | API/Route | Backend Service | Data/Storage | External Integration | Status |
| --- | --- | --- | --- | --- | --- | --- |
| Health / readiness | API key box status | `GET /health` | OCR/structure/docling/VL probes | — | Local engines | **Implemented** |
| Upload PDF/DOCX | `/` dropzone | `POST /api/v1/documents/upload` | `validate_pdf_upload`, `enqueue_processing` | `uploads/`, `documents` | — | **Implemented** |
| Async processing | Results poll | `GET /api/v1/documents/{id}` | `processing_service` | status columns | — | **Implemented** |
| Hybrid OCR field extract | Results Fields tab | `GET …/results` | `ExtractionService.process` | `results.payload_json` | Paddle/Tesseract/PyMuPDF | **Implemented** |
| Raw line dump | Results JSON/raw tab | `GET …/raw` | `ResultsRepository.get_raw` | `results.raw_json` | — | **Implemented** |
| Open source file | Open PDF link | `GET …/source` | `FileResponse` | upload path | — | **Implemented** |
| Field corrections | Save changed fields | `PATCH …/fields` | `ResultsRepository.apply_corrections` | `corrections` | — | **Implemented** |
| Verify document | Mark verified | `POST …/verify` | `DocumentRepository.update_status` | `documents.verified*` | Auth reviewer | **Implemented** (needs auth) |
| Reprocess | Reprocess buttons | `POST …/reprocess` | `enqueue_processing` | clears verification | — | **Implemented** |
| Delete document | — (no UI) | `DELETE …/{id}` | purge file + results | tombstone status | — | **Unused** (API only) |
| Document history | `/history` | `GET /api/v1/documents` | `DocumentRepository.list` | `documents` | — | **Partially Implemented** (no filter/pager UI) |
| Template fingerprints | — | `GET /api/v1/templates` | `TemplateService.list_profiles` | `templates` | — | **Unused** (UI); fingerprint remember **Implemented** |
| Standard IR JSON | Raw view “template” | `GET …/standard`, `…/template.json` | `IrStandardService` / `build_template_json` | payload `standard_ir` | Local VLM | **Implemented** when enabled; else fallback |
| Standard DOCX export | — (no UI) | `GET …/standard.docx`, blank template | `render_docx` | — | — | **Unused** (API only) |
| Person images | Person Images tab | `…/person-images*`, `…/report_result` | `extractor` / `service` | `output/` | YuNet/OpenCV | **Implemented** (integrated/unified entry) |
| Unified classify/route | Unified upload | `/api/v1/unified/*` | `classification`, `coordinator` | `data/unified/` | CS worker | **Implemented** |
| Batch OCR + apply | CLI | `python -m ocr_batch …` | workers, `apply.py` | jobs.db, DOPAMS | File server, Tomcat | **Implemented** / apply **Unverified** live |
| Docling assist | Pipeline notes | (internal) | `DoclingService` | page summary flags | Docling | **Partially Implemented** |
| VL hard-page escalate | Pipeline notes | (internal) | `VlService` | unresolved items | PaddleOCR-VL | **Partially Implemented** |
| API key session | Header form | client-only + `/health` | `auth.py` | sessionStorage | — | **Implemented** |
| Retention purge | Startup | — | `purge_expired` | deletes files/results | — | **Implemented** |
| Network offline guard | Startup | — | `install_network_guard` | patches socket | — | **Implemented** |

---

## 5. Important Button & Action Audit

| Module | User Action | What User Expects | What Actually Happens | Technical Flow | Outcome | Status |
| --- | --- | --- | --- | --- | --- | --- |
| Upload | Drop/select PDF/DOCX → **Upload & process** | Document accepted; processing starts | Client validates extension; XHR multipart upload; 202 → redirect `/results/{id}` | UI `initUploadPage` → `POST /api/v1/documents/upload` → store file → DB row → `enqueue_processing` → `ExtractionService` | Results page polls to completion | **Implemented** |
| Upload | Use API key / health | Auth works when enabled | Key saved in sessionStorage; health may hide key box | `GET /health` | Status line / key box | **Implemented** |
| History | Open filename | View results | Navigate to `/results/{id}` | Anchor href | Results page | **Implemented** |
| History | **Reprocess** | Re-run OCR | `POST …/reprocess`; list refresh | operator role | New processing cycle | **Implemented** |
| History | Filter / next page | Narrow list | **No UI**; API supports `status`, `verified`, `limit`, `offset` | — | Always `limit=100` | **Unused** API / **Partial** UI |
| History | Delete | Remove document | **No button**; API exists for admin | `DELETE …/{id}` | — | **Unused** |
| Results | Poll while processing | Live progress | `GET document` every ~2.5s | `get_progress` while processing | Progress note | **Implemented** |
| Results | **Open PDF** | View original | `href="#"` prevented; blob fetch of source | `GET …/source` | New tab blob URL | **Implemented** |
| Results | Edit field + **Save** | Persist corrections | Collect dirty inputs → PATCH | `apply_corrections`; reopens verified | Updated fields + audit | **Implemented** |
| Results | **Mark verified** + notes | Lock as reviewed | Requires notes; POST verify | `require_role("reviewer")` — fails if auth off | Verified status **or** 403 | **Implemented** (blocked without auth) |
| Results | **Reprocess** | Retry failed/partial | POST reprocess; resume poll | Clears verification | New extraction | **Implemented** |
| Results | Fields / JSON tabs | Switch views | Client panels; lazy raw/template fetch | `GET …/raw`, `…/template.json` | JSON shown | **Implemented** |
| Results | Filter fields | Find label/value | Client-side filter on rows | `#field-filter` | Rows hidden | **Implemented** |
| Results | Correction history | See audit trail | `<details>` toggle loads table | `GET …/corrections` | History table | **Implemented** |
| Results | Download standard.docx | Export Word | **No UI control** | API `GET …/standard.docx` exists | — | **Unused** |
| Unified upload | Type select + upload | Auto-route or ask | Classify; maybe `awaiting_type` | Unified routes + coordinator | Results or choice card | **Implemented** |
| Unified | Choose CS / IR / Discard | Resolve ambiguity | Route or DELETE intake | `…/intakes/{id}/route`, DELETE | Extraction or discard | **Implemented** |
| Person Images | Open tab / rerun / download report | See faces; refresh; export | Mount tab; poll; POST run; GET report | person_images routes | Grid + JSON | **Implemented** (when attached) |
| Nav | Upload / History / API Docs | Navigate | Plain links; docs conditional | Templates `base.html` | Pages / Swagger | **Implemented** |

---

## 6. Major Application Workflows

### 6.1 IR upload → extract → review → verify

#### Business terms

Operator uploads an interrogation report. System extracts printed labels/values. Operator corrects errors and a reviewer marks the document verified.

#### Technical terms

```text
User: Upload & process
  ↓
Frontend: app.js XHR → POST /api/v1/documents/upload
  ↓
routes_upload.upload_document → validate_pdf_upload → write uploads/
  ↓
DocumentRepository.create (UPLOADED) → QUEUED → enqueue_processing
  ↓
process_document → ExtractionService.process
  ↓
  Path A (IR_STANDARD_ENABLED): VLM map → standard_ir + fields
  Path B (default): Pdf/Docx → page_router → OCR/structure/(docling) → build_fields
  ↓
ResultsRepository save payload + raw; reapply corrections; status COMPLETED|FAILED
  ↓
UI poll GET /documents/{id} → GET /results → edit → PATCH /fields → POST /verify
```

**Evidence:** `app/api/routes_upload.py`, `app/services/processing_service.py`, `app/services/extraction_service.py`, `app/static/js/app.js`, `app/api/routes_results.py`.

### 6.2 Standard-template IR (optional)

#### Business

Produce a fixed multi-section IR aligned to the agency template (JSON + DOCX), without inventing missing fields.

#### Technical

When `IR_STANDARD_ENABLED=true` and LLM settings point at a local OpenAI-compatible server: DOCX→markdown or PDF pages→VLM transcription→per-section map→`validator.build_standard`. On VLM failure: warning `STANDARD_IR_FALLBACK` and Path B OCR. Exports via `routes_standard`.

**Evidence:** `extraction_service._process_standard`, `ir_standard/*`, `.env.example` IR_STANDARD_* / LLM_* keys.  
**Runtime of VLM quality:** **Unverified** in this session.

### 6.3 Unified classify → route

#### Business

One portal for charge sheets and interrogation reports; system picks the right extractor or asks the user.

#### Technical

`unified` gateway intercepts upload → `classification` (sniff + text/OCR probe + dual detectors) → auto route or `awaiting_type` → IR in-process ASGI or CS HTTP worker → optional person images for IR → `report_result` 2.0 envelope.

**Evidence:** `unified/classification.py`, `unified/coordinator.py`, `unified/routes.py`, `unified/static/unified.js`, `docs/UNIFIED_ARCHITECTURE.md`.

### 6.4 Person-image extraction

#### Business

Pull photograph-like images of persons from an IR for downstream use.

#### Technical

After IR upload (integrated/unified), middleware/hooks start async extract → YuNet face filter → store under `output/` → UI tab; `report_result` combines OCR + images.

**Evidence:** `integrations/person_images/{hooks,service,extractor,routes,store}.py`.

### 6.5 Batch DOPAMS OCR

#### Business

Queue many IR/CS files from DOPAMS, OCR them offline, optionally write structured results back.

#### Technical

`manifest` (read-only PG) → SQLite `jobs.db` → `run` (ir_worker + cs_worker) → download via `fileserver` → local extract → `plan` / `apply` gated by `BATCH_ALLOW_DB_WRITES=yes`.

**Evidence:** `ocr_batch/__main__.py`, `manifest.py`, `runner.py`, `apply.py`, `RUNBOOK.md`.  
**Live DOPAMS write success:** **Unverified**.

---

## 7. Backend / API / Service Mapping

### 7.1 Host IR REST API

| Method | Path | Role | Module |
| --- | --- | --- | --- |
| GET | `/health` | public | `routes_health` |
| POST | `/api/v1/documents/upload` | operator | `routes_upload` |
| GET | `/api/v1/documents` | viewer+ | `routes_documents` |
| GET | `/api/v1/documents/{id}` | viewer+ | `routes_documents` |
| GET | `/api/v1/documents/{id}/source` | viewer+ | `routes_documents` |
| POST | `/api/v1/documents/{id}/reprocess` | operator | `routes_documents` |
| DELETE | `/api/v1/documents/{id}` | admin | `routes_documents` |
| GET | `/api/v1/templates` | viewer+ | `routes_documents` |
| GET | `/api/v1/documents/{id}/results` | viewer+ | `routes_results` |
| GET | `/api/v1/documents/{id}/raw` | viewer+ | `routes_results` |
| GET | `/api/v1/documents/{id}/corrections` | viewer+ | `routes_results` |
| PATCH | `/api/v1/documents/{id}/fields` | operator | `routes_results` |
| POST | `/api/v1/documents/{id}/verify` | reviewer | `routes_results` |
| GET | `/api/v1/documents/{id}/standard` | viewer+ | `routes_standard` |
| GET | `/api/v1/documents/{id}/template.json` | viewer+ | `routes_standard` |
| GET | `/api/v1/documents/{id}/standard.docx` | viewer+ | `routes_standard` |
| GET | `/api/v1/standard-ir/template.docx` | viewer+ | `routes_standard` |
| GET | `/`, `/history`, `/results/{id}` | HTML pages | `main.py` |

### 7.2 Person-images API (when attached)

| Method | Path |
| --- | --- |
| GET | `/api/v1/documents/{id}/person-images` |
| GET | `/api/v1/documents/{id}/person-images/files/{run}/{name}` |
| POST | `/api/v1/documents/{id}/person-images/run` |
| GET | `/api/v1/documents/{id}/report_result` |

### 7.3 Unified API (selected)

| Path | Role |
| --- | --- |
| `POST /api/v1/documents/upload` (intercepted) | Classify + dispatch |
| `POST /api/v1/unified/upload` | Alias (**Unused** by UI; UI uses documents/upload) |
| `POST /api/v1/unified/classify` | Dry-run classify (**Unused** by UI) |
| `GET/POST/DELETE /api/v1/unified/intakes…` | Manual type choice |
| `GET /api/v1/unified/documents/{id}` | Coordinator view |
| `GET /api/v1/unified/health` | Layer + worker (**Unused** by main UI health box) |
| Merged history / CS proxy / `/cs-static/` | Charge-sheet worker passthrough |

### 7.4 Database tables (host)

| Table | Model | Used by |
| --- | --- | --- |
| `documents` | `DocumentRecord` | Upload, status, verify, list |
| `results` | `ResultRecord` | Extraction payload + raw |
| `corrections` | `CorrectionRecord` | Field edits + verification notes |
| `templates` | `TemplateRecord` | Fingerprint profiles; `mapping_json` column **unused at extract** |

### 7.5 External / supporting systems map

| Component | Used by features |
| --- | --- |
| PyMuPDF / python-docx | IR & CS extraction |
| PaddleOCR / Tesseract | Scanned pages |
| PP-Structure | Table assist |
| Docling | Optional digital-form assist (partial) |
| PaddleOCR-VL | Optional hard-page escalate (partial) |
| Local VLM HTTP | Standard IR path |
| YuNet ONNX | Person images |
| SQLite (app / unified registry / batch jobs) | Persistence |
| PostgreSQL app URL | Optional host DB |
| DOPAMS PG + file server + Tomcat | Batch only |
| vendor charge_sheet_ocr | Unified CS + batch CS |

### 7.6 Orphan / mismatch inventory

| Item | Classification | Evidence |
| --- | --- | --- |
| `DELETE /documents/{id}` | **Unused** by UI | No delete control in `app.js` |
| `GET /templates` | **Unused** by UI | No templates page |
| `GET …/standard.docx`, blank template | **Unused** by UI | Only `template.json` used in raw view |
| `POST /api/v1/unified/classify` | **Unused** by UI | Classify happens inside upload |
| `POST /api/v1/unified/upload` | **Unused** alias | UI posts to `/api/v1/documents/upload` |
| Template `mapping_json` | **Unused** at extract | Column exists; extract uses fingerprint only |
| Docling markdown → fields | **Partial** | Flags/notes set; markdown not merged into `build_fields` |
| VL text → fields | **Partial** | Comment: re-parse “too heavy”; unresolved evidence only |
| CSS `.btn.danger`, `.person-card` | **Unused** styles | No matching markup in current JS |
| Root README | Doc gap | Omits unified/batch/person_images; IR_OCR paths |
| `ocr_batch/README.md` “loader not done” | Doc **Broken**/stale | Contradicts `apply.py` / RUNBOOK |
| `app/__init__.py` charge-sheet title | Naming drift | Host is IR service |
| Person-image retention vs DELETE | Gap | `output/` not purged with document delete |

---

## 8. User Roles

Defined in `app/security/auth.py` (`ROLE_ORDER`):

| Role | Access | Can do | Restrictions |
| --- | --- | --- | --- |
| **viewer** | Read documents/results/raw/standard | List, get, download source/exports | Cannot upload/correct/verify/delete |
| **operator** | viewer + mutate content | Upload, reprocess, PATCH fields | Cannot verify or delete |
| **reviewer** | operator + verify | Mark verified (notes required) | Cannot delete |
| **admin** | all | Delete documents | — |
| **local-unauthenticated** (auth off) | Loopback only | Treated as operator | **Cannot verify** (requires authenticated reviewer); non-loopback → 403 |

Keys: `API_KEY` (admin “default”) and/or `API_KEYS=name:secret:role`. Placeholder/weak keys rejected (`PLACEHOLDER_KEYS`, min length 16).

UI pages themselves are not API-key gated; API calls from the browser send `X-API-Key` from sessionStorage when present.

---

## 9. Functional Use Cases

### UC-1 — Extract fields from an interrogation report

```text
Use Case: Digitize an IR PDF/DOCX into editable fields
↓
Actor: Operator
↓
Trigger: Upload on `/`
↓
User Actions: Select file → Upload & process → wait on results → edit → Save
↓
Application Processing: Validate → queue → hybrid extract → store ChargeSheetData 2.0.0
↓
Systems: FastAPI, ExtractionService, SQLite, uploads/
↓
Final Outcome: Completed document with fields[] for human review
```

**Status:** **Implemented**

### UC-2 — Verify extraction for record quality

```text
Use Case: Attest that fields are correct
↓
Actor: Reviewer (authenticated)
↓
Trigger: Mark verified with notes
↓
User Actions: Enter notes → Mark verified
↓
Application Processing: POST /verify → status verified + correction audit entry
↓
Systems: auth RBAC, documents/corrections tables
↓
Final Outcome: Document marked verified (or 403 if auth disabled)
```

**Status:** **Implemented** (unavailable under default `ENABLE_AUTH=false`)

### UC-3 — Map IR onto standard template

```text
Use Case: Produce standard-section IR JSON/DOCX
↓
Actor: Operator (with VLM configured)
↓
Trigger: Upload while IR_STANDARD_ENABLED=true
↓
User Actions: Upload; optionally open template JSON view; API may fetch DOCX
↓
Application Processing: VLM transcribe/map → build_standard → fields_from_standard
↓
Systems: Local VLM, ir_standard package
↓
Final Outcome: standard_ir in payload; DOCX via API (UI download missing)
```

**Status:** **Implemented** path; VLM quality **Unverified**; DOCX UI **Unused**

### UC-4 — Unified dual-document intake

```text
Use Case: One desk uploads either charge sheet or IR
↓
Actor: Operator on unified UI
↓
Trigger: Upload on unified `/`
↓
User Actions: Optionally set type; upload; if asked, choose CS/IR or discard
↓
Application Processing: Classify → route to IR host or CS worker → optional images
↓
Systems: unified gateway, vendor CS worker, person_images
↓
Final Outcome: Results for correct document type + coordinator metadata
```

**Status:** **Implemented**

### UC-5 — Extract person photos from IR

```text
Use Case: Isolate face images from report
↓
Actor: Operator (integrated/unified)
↓
Trigger: Automatic after IR upload; optional Rerun
↓
User Actions: Open Person Images tab; download report_result.json
↓
Application Processing: Extract embedded images → YuNet filter → store output/
↓
Systems: OpenCV, ONNX model, output/
↓
Final Outcome: Image grid + combined JSON
```

**Status:** **Implemented** when entry point attaches integration

### UC-6 — Bulk OCR from DOPAMS

```text
Use Case: Offline process many linked media files
↓
Actor: Batch operator
↓
Trigger: ocr_batch manifest → run → optional apply
↓
User Actions: CLI commands; doctor checks; gated --yes writes
↓
Application Processing: Queue jobs; download; IR/CS workers; plan/apply SQL
↓
Systems: DOPAMS PG, file server, jobs.db, host+vendor apps
↓
Final Outcome: result.json artifacts; optional DB rows
```

**Status:** CLI **Implemented**; production apply **Unverified**

---

## 10. Module Dependencies

### 10.1 Host IR dependency chain

```text
UI (templates + app.js)
   ↓
FastAPI routes (upload / documents / results / standard / health)
   ↓
Repositories (documents, results, templates)
   ↓
processing_service → ExtractionService
   ↓
pdf_service / docx_service / page_router / ocr / structure / docling / vl
   ↓
field_builder / document_detector / template_service
   ↓
SQLite (or configured DATABASE_URL) + uploads/
```

Optional branch:

```text
ExtractionService._process_standard
   ↓
IrStandardService → ir_standard (vlm_client, mapper, validator, docx_writer)
   ↓
Local VLM HTTP (LLM_BASE_URL)
```

### 10.2 Cross-module relationships

```mermaid
flowchart TD
    APP[app/ IR host]
    PI[integrations/person_images]
    UNI[unified/]
    VEN[vendor/charge_sheet_ocr]
    BAT[ocr_batch/]
    EVAL[evaluation + scripts]

    PI -->|attach imports| APP
    UNI -->|ASGI gateway to| APP
    UNI -->|HTTP worker| VEN
    UNI -->|reuses| PI
    BAT -->|imports IR pipeline| APP
    BAT -->|CS worker cwd| VEN
    BAT -->|IR photos| PI
    EVAL -.->|offline only| APP
```

**Shared state:** Host DB vs unified registry DB vs batch jobs DB are **separate**. Unified stores originals under `data/unified/`. Person images write under `output/`.

---

## 11. Implementation Status

| Area | Status | Notes |
| --- | --- | --- |
| IR upload + hybrid extract + results UI | **Implemented** | Core product path |
| Corrections + history + reprocess | **Implemented** | |
| Verification | **Implemented** | Requires `ENABLE_AUTH` + reviewer key |
| Standard IR VLM path | **Implemented** (code) | Enable flags; quality **Unverified** here |
| Standard DOCX API | **Implemented** | No UI button |
| Health + security headers + offline guard | **Implemented** | |
| Auth RBAC | **Implemented** | Off by default |
| Retention purge | **Implemented** | Startup |
| Person images | **Implemented** | Alternate entry only |
| Unified gateway | **Implemented** | Alternate entry |
| Vendored CS extractor | **Implemented** as worker | Snapshot; integrity via `verify_integrity.py` |
| Batch queue/run | **Implemented** | |
| Batch DB apply | **Implemented** (code + tests) | Live DOPAMS **Unverified** |
| Docling assist | **Partially Implemented** | Runs; does not feed field builder |
| VL Gate 4 | **Partially Implemented** | Evidence only; no field rebuild |
| Template mapping_json | **Unused** | Stored capability unused |
| History filter/pagination UI | **Partially Implemented** | API yes, UI no |
| Document delete UI | **Unused** | API only |
| Cloud AI | Not present | Explicitly disabled by defaults |

No literal `TODO`/`FIXME`/`NotImplementedError` feature stubs were found in `app/` application logic (defensive `pass` in exception handlers only).

---

## 12. Gaps / Issues / Unused Functionality

1. **Naming / positioning risk:** Folder and `app/__init__.py` say charge sheet; runtime host is IR. Stakeholders can mis-deploy or mis-document.  
2. **Four entry points:** Easy to run IR-only and miss person images / unified / batch.  
3. **Verify unavailable by default:** `ENABLE_AUTH=false` → local operator cannot verify.  
4. **Docling & VL partial:** Assists recorded but fields not rebuilt from their text (`extraction_service.py`).  
5. **Template learning incomplete:** Fingerprints remembered; `mapping_json` never applied during extraction.  
6. **UI gaps:** No delete, no history filters/pagination, no standard.docx download, no templates browser.  
7. **Unused unified endpoints:** classify-only and upload alias not used by UI.  
8. **Person-image cleanup gap:** Document DELETE does not clear `output/` artifacts.  
9. **Documentation drift:** Root README omits secondary systems; batch README contradicts RUNBOOK on apply; some accuracy docs still charge-sheet-framed in IR host tree; `unified/images.py` header claims CS+IR while code restricts images to IR.  
10. **Batch production risk:** File server / Tomcat / apply against live DOPAMS not verified in this audit.  
11. **OpenAPI docs CDN:** When `API_DOCS_ENABLED=true`, Swagger CSP allows jsdelivr — tension with strict offline posture (documented in CSP in `main.py`).  
12. **Evidence insufficient to verify:** Live OCR accuracy, VLM section quality, GPU VL path, and end-to-end batch apply against real DOPAMS in this session.

---

## 13. Evidence & Code References

### Frontend

```text
app/templates/base.html, index.html, history.html, results.html
app/static/js/app.js          — initUploadPage, initResultsPage, initHistoryPage
app/static/css/styles.css
unified/templates/unified_index.html
unified/static/unified.js, unified_images.js, unified.css
integrations/person_images/static/person_images.js
```

### Backend (host)

```text
app/main.py                   — create_app, pages, security headers
app/config.py                 — Settings / feature flags
app/models.py                 — documents, results, corrections, templates
app/db.py                     — init_db
app/api/routes_*.py           — REST surface
app/services/processing_service.py
app/services/extraction_service.py
app/services/ocr_service.py, pdf_service.py, docx_service.py, page_router.py
app/services/field_builder.py, ir_standard_service.py, retention_service.py
app/ir_standard/              — schema, mapper, vlm_client, docx_writer, …
app/security/auth.py, files.py, network_guard.py
app/repositories/*
```

### Integrations / unified / batch / vendor

```text
integrations/person_images/{app,wiring,hooks,routes,service,extractor,store}.py
unified/{app,factory,gateway,routes,coordinator,classification,report}.py
unified/adapters/{interrogation,charge_sheet,worker}.py
unified/provenance.json, vendor_manifest.json
vendor/charge_sheet_ocr/      — unmodified CS snapshot
ocr_batch/{__main__,manifest,runner,ir_worker,cs_worker,apply,plan,fileserver}.py
```

### Config / launch / tests

```text
.env.example, .env.batch.example, unified/.env.unified.example
run.ps1, run_integrated.ps1, run_unified.ps1, run_batch.ps1, run_batch.sh
requirements.txt, pytest.ini, tests/** 
docs/UNIFIED_ARCHITECTURE.md, ocr_batch/RUNBOOK.md
```

### Key implementation notes (summarized, not dumped)

- Upload accepts PDF/DOCX via magic sniff despite historical “PDF” naming (`security/files.py` + `routes_upload.py`).  
- Every extraction sets `requires_human_review=True` (pipeline design).  
- Standard schema includes section **0** narrative plus sections **1–32** → **33** `SectionSpec` entries.  
- Auth loopback principal cannot satisfy `require_role("reviewer")` because `authenticated=False`.

---

## 14. Overall Application Summary

### What the Application Does

It is a **local, privacy-oriented document extraction platform** centered on **interrogation reports**, with a **vendored charge-sheet OCR worker**, optional **face-image extraction**, a **unified dual-document gateway**, and a **batch DOPAMS OCR/apply CLI**. Users upload documents; the system extracts printed fields (or maps to a standard IR template via a local VLM); humans correct and verify; optional layers enrich with images or bulk processing.

### Primary Users

Police/CCTNS-oriented **operators**, **reviewers**, **admins**, and **batch/integration operators** working with confidential IR and charge-sheet documents on controlled hosts.

### Major Capabilities

- Hybrid offline OCR/layout extraction (schema 2.0.0 field lists)  
- Optional standard-template IR (sections 0–32) via local VLM  
- Human correction, verification, reprocess, correction audit  
- Optional person-image extraction and combined `report_result`  
- Unified classify-and-route for charge sheet vs IR  
- Batch manifest/run/plan/apply against DOPAMS-oriented systems  

### Major Business Use Cases

1. Digitize a single IR for review  
2. Verify an extraction for quality control  
3. Produce standard-template IR artifacts  
4. Intake either charge sheet or IR through one UI  
5. Extract person photographs from an IR  
6. Bulk-OCR DOPAMS-linked documents offline  

### Key Technical Components

FastAPI host (`app/`), hybrid `ExtractionService`, `ir_standard` + VLM client, SQLite/SQLAlchemy, optional Docling/VL, `integrations/person_images`, `unified` gateway + `vendor/charge_sheet_ocr` worker, `ocr_batch` CLI, evaluation scripts.

### Implementation Status

**Core IR interactive path is Implemented.** Unified and person-images are Implemented as alternate entry points. Batch OCR is Implemented; live DOPAMS write-back is Unverified here. Docling/VL field integration and template `mapping_json` application are Partially Implemented / Unused. Several admin/export APIs lack UI.

### Major Gaps / Risks

Naming mismatch; default auth disables verification; multiple launch modes; incomplete Docling/VL→fields wiring; unused template mappings and several APIs; person-image retention gap; documentation drift; unverified production batch apply.

### Overall Assessment

This repository is a **mature local extraction stack for interrogation reports**, extended into a **multi-product merge** (IR host + vendored charge-sheet + unified gateway + batch). For stakeholders asking *“What is this application?”*: it is **not only a charge-sheet OCR folder name**—it is primarily an **IR extraction service** that can also process **charge sheets** when started in unified or batch modes. Users can **actually** upload, extract, correct, reprocess, and (with auth) verify documents; with the right entry point they can also classify dual document types, extract person images, and run bulk OCR. Features that look complete in the API or pipeline notes but are incomplete in practice (Docling/VL→fields, template mapping, some UI/exports, live batch apply) are called out above with code evidence rather than assumed from names.

---

*End of audit. No application source files were modified; this Markdown report is the sole deliverable of the analysis exercise.*
