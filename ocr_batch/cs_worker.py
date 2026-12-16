"""Charge-sheet worker process: charge sheets (PDF / DOCX) -> result.json with the raw OCR content.

Run with the CHARGE_SHEET_OCR interpreter, from the vendored service folder (so that ITS ``app`` package is the one imported):

    cd vendor\\charge_sheet_ocr ; <cs python> -m ocr_batch.cs_worker --id cs-1     (PYTHONPATH must contain the repository root)

No schema is imposed: the result keeps every field the service found (label + value as printed), the raw lines, and the
full text per page. Nothing here imports the IR_OCR ``app`` package.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))  # appended: the vendored ``app`` (current directory) must win over IR_OCR's ``app``

from ocr_batch.config import load_settings  # noqa: E402

_extractor = None


def _prepare_env(settings, worker_id: str) -> None:
    from ocr_batch.config import apply_worker_service_env

    work = settings.work_dir / worker_id
    work.mkdir(parents=True, exist_ok=True)
    # Repo-root .env.batch → process env (this process cwd is vendor/charge_sheet_ocr).
    apply_worker_service_env()
    os.environ.setdefault("PPSTRUCTURE_ENABLED", "false")
    os.environ["DOCLING_ENABLED"] = "false"  # its assist saves a one-page copy of the PDF to a temp file: nothing of the original goes to disk
    # Opt-in VLM; charge sheets use Paddle (remote gpu_ocr) for page OCR — VLM page-OCR
    # contends with IR on a single Ollama slot and was failing scanned COURT PDFs in <1s
    # when OCR_REMOTE_URL never reached this process.
    os.environ["VLM_ENABLED"] = "true" if settings.cs_use_vlm else "false"
    if settings.cs_use_vlm:
        os.environ.setdefault("VLM_TRANSCRIBE_ENGINE", "paddleocr")
        os.environ.setdefault("VLM_FALLBACK_ENGINE", "paddleocr")
    os.environ["UPLOAD_DIR"] = str(work / "uploads")
    os.environ["RETENTION_DAYS"] = "0"
    os.environ["STORE_PAGE_TEXT"] = "false"
    os.environ["ENABLE_AUTH"] = "false"
    os.environ["OCR_DPI"] = str(settings.ocr_dpi)
    os.environ["DATABASE_URL"] = f"sqlite:///{(work / 'unused.db').as_posix()}"


def _get_extractor():
    global _extractor
    if _extractor is None:
        from app.services.extraction_service import ExtractionService
        from ocr_batch.memdoc import install_memory_support

        _extractor = ExtractionService(db=None)
        install_memory_support()  # the vendored PDF service now accepts the in-memory document (the snapshot itself is not edited)
    return _extractor


def _docx_text(doc) -> str:
    """Plain text of a DOCX (paragraphs, then each table as pipe-separated rows). No layout/positions, which is why DOCX
    charge sheets get no ``fields`` -- ``cs_keys.extract_keys`` falls back to its text-regex reading for them."""
    from docx import Document

    document = Document(doc)
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def process_cs(ctx):
    from ocr_batch import validate
    from ocr_batch.common import Outcome
    from ocr_batch.cs_keys import extract_keys

    if ctx.file_kind not in ("pdf", "docx"):  # the vendored service reads PDFs; DOCX is read natively (see _docx_text)
        return Outcome("unsupported", {"processing": {"pipeline": "charge_sheet_ocr", "status": "unsupported"}},
                       error=f"charge sheets are read from PDF or DOCX only (this file is {ctx.file_kind})")

    warnings: list = []
    raw_doc = None
    if ctx.file_kind == "docx":
        pipeline = "charge_sheet_ocr_docx"
        ctx.progress("Reading the Word document")
        raw_text = _docx_text(ctx.doc)
        payload: dict = {"fields": [], "document_info": {}}
        pages, scanned = None, 0
        status = "complete" if raw_text.strip() else "failed"
    else:
        pipeline = "charge_sheet_ocr"
        ex = _get_extractor()
        data = ex.process(ctx.doc, progress=ctx.progress)
        payload = data.model_dump(mode="json")
        pages = len(data.page_summaries)
        status = data.extraction_status.value
        texts = getattr(ex, "last_page_texts", {}) or {}
        raw_text = "\n\n".join(f"[page {n}]\n{t}" for n, t in sorted(texts.items()))
        try:
            raw_doc = ex.last_raw.model_dump(mode="json")
        except Exception:  # noqa: BLE001
            pass
        scanned = sum(1 for p in data.page_summaries if p.text_source != "native")
        warnings = list(data.extraction_warnings)[:20]

    if status == "failed" or not raw_text.strip():
        return Outcome("failed", {"processing": {"pipeline": pipeline, "status": "failed", "pages": pages,
                                                 "warnings": warnings}},
                       pages=pages, error="no usable text could be read", summary={"status": "failed"})

    keys = extract_keys(payload.get("fields", []), raw_text)
    expected = {k: ctx.meta.get(k) for k in ("cctns_fir_num", "chargesheet_no", "court_case_num")}
    found = validate.text_contains_values(raw_text, {"fir_num": expected["cctns_fir_num"],
                                                      "chargesheet_no": expected["chargesheet_no"],
                                                      "court_case_num": expected["court_case_num"]})
    result = {
        "meta": ctx.meta,
        "processing": {"pipeline": pipeline, "status": status, "pages": pages, "pages_ocr": scanned,
                       "warnings": warnings, "document_type": payload.get("document_info", {}).get("document_type")},
        "raw": {"text": raw_text, "lines": raw_doc},
        "ocr": {"payload": payload},
        "keys": keys,
        "validation": {"cctns_values_found_in_text": found,
                       "all_found": bool(found) and all(found.values())},
    }
    summary = {"status": status, "pages": pages, "pages_ocr": scanned, "fields": len(payload.get("fields", [])),
               "cctns_values_found": found}
    return Outcome("done", result, pages=pages, summary=summary)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", default=f"cs-{os.getpid()}")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--wait", action="store_true")
    args = ap.parse_args(argv)
    settings = load_settings()
    _prepare_env(settings, args.id)
    from ocr_batch.common import run_worker

    run_worker("cs", args.id, process_cs, settings, once=not args.wait, limit=args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
