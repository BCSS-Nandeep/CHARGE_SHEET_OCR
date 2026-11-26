"""IR worker process: interrogation reports (PDF / DOCX) -> result.json (+ person images).

Run from the repository root with the IR_OCR interpreter:  python -m ocr_batch.ir_worker --id ir-1

Fast path (default): DOCX is read natively and mapped by the rule reader (``ocr_batch.ir_rules``), which feeds the existing
validator; PDF goes through IR_OCR's own text-layer / OCR pipeline and the same rule reader. Set BATCH_IR_USE_VLM=1 to use
the local model for the template mapping instead (slow on a CPU).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ocr_batch.config import load_settings  # noqa: E402  (stdlib only; safe before the env is prepared)


def _prepare_env(settings, worker_id: str) -> None:
    """Settings of the IR_OCR app for a batch worker. Environment variables win over its .env file."""
    work = settings.work_dir / worker_id
    work.mkdir(parents=True, exist_ok=True)
    os.environ["IR_STANDARD_ENABLED"] = "true" if settings.ir_use_vlm else "false"
    os.environ["LLM_ENABLED"] = "true" if settings.ir_use_vlm else os.environ.get("LLM_ENABLED", "false")
    os.environ.setdefault("PPSTRUCTURE_ENABLED", "false")  # the audit found PP-Structure never reaches the fields
    os.environ["UPLOAD_DIR"] = str(work / "uploads")
    os.environ["RETENTION_DAYS"] = "0"
    os.environ["STORE_PAGE_TEXT"] = "false"
    os.environ["ENABLE_AUTH"] = "false"
    os.environ["OCR_DPI"] = str(settings.ocr_dpi)


_extractor = None


def _get_extractor():
    global _extractor
    if _extractor is None:
        from app.services.extraction_service import ExtractionService  # heavy: loads the OCR engine once per process

        _extractor = ExtractionService(db=None)
    return _extractor


def process_ir(ctx):
    from ocr_batch import irmap, validate
    from ocr_batch.common import Outcome
    from ocr_batch.ir_rules import rule_map_markdown

    settings = ctx.settings
    warnings = []
    payload = None
    raw_text = ""
    pages = None
    raw_doc = None
    ocr_status = "complete"
    pipeline = "ir_rules_docx"

    if settings.ir_use_vlm:
        data = _get_extractor().process(ctx.path, progress=ctx.progress)
        payload = data.model_dump(mode="json")
        standard = (payload.get("standard_ir")) or None
        pages = len(data.page_summaries)
        ocr_status = data.extraction_status.value
        raw_text = _page_text(_get_extractor())
        pipeline = "ir_vlm"
        if standard is None:
            warnings.append("VLM mapping unavailable; rule reader used")
    else:
        standard = None

    if standard is None:
        if ctx.file_kind == "docx":
            from app.ir_standard.docx_markdown import docx_to_markdown

            ctx.progress("Reading the Word document")
            markdown = docx_to_markdown(ctx.path)
            raw_text = markdown
            standard = rule_map_markdown(markdown, "docx_native", ctx.progress)
        else:
            ex = _get_extractor()
            data = ex.process(ctx.path, progress=ctx.progress)
            payload = data.model_dump(mode="json")
            pages = len(data.page_summaries)
            ocr_status = data.extraction_status.value
            raw_text = _page_text(ex)
            raw_doc = ex.last_raw.model_dump(mode="json")
            warnings.extend(list(data.extraction_warnings)[:20])
            pipeline = "ir_ocr_pdf"
            if ocr_status == "failed" or not raw_text.strip():
                return Outcome("failed", {"processing": {"pipeline": pipeline, "status": "failed", "pages": pages,
                                                         "warnings": warnings}},
                               pages=pages, error="no usable text could be read", summary={"status": "failed"})
            standard = rule_map_markdown(raw_text, "pdf_text", ctx.progress)

    mapped = irmap.to_ir54(standard, ctx.meta)
    check = validate.cross_check_ir(mapped["ocr_values"], ctx.meta)  # what the REPORT says, against CCTNS
    n_own, n_all = irmap.fields_filled(mapped)

    images = {"total": 0, "unreadable": 0, "saved": []}
    try:
        from integrations.person_images.extractor import save_person_images

        data_bytes = ctx.path.read_bytes()
        images = save_person_images(f"report.{ctx.file_kind}", data_bytes, ctx.out_dir / "images", base_name="person")
    except FileExistsError:
        warnings.append("images already extracted for this job")
    except Exception as exc:  # noqa: BLE001 - photos are optional; never fail the report for them
        warnings.append(f"image extraction failed: {type(exc).__name__}")

    flag_codes = sorted({f["code"] for f in standard.get("review_flags", [])})
    result = {
        "meta": ctx.meta,
        "processing": {"pipeline": pipeline, "status": ocr_status, "pages": pages, "warnings": warnings,
                       "reader": standard.get("reader", "vlm"), "evidence": "docx_native" if ctx.file_kind == "docx" else "pdf_text"},
        "raw": {"text": raw_text, "lines": raw_doc},
        "ocr": {"payload": payload},
        "standard_ir": standard,
        "ir54": mapped,
        "validation": {**check, "format_rejected": mapped["rejected"], "review_flags": flag_codes,
                       "columns_from_report": n_own, "columns_possible": n_all},
        "images": {"total_found": images.get("total", 0), "unreadable": images.get("unreadable", 0),
                   "saved": images.get("saved", []), "dir": "images"},
    }
    summary = {"status": ocr_status, "confidence": check["confidence"], "columns_filled": n_own,
               "images": len(images.get("saved", [])), "flags": len(standard.get("review_flags", []))}
    return Outcome("done", result, pages=pages, summary=summary)


def _page_text(extractor) -> str:
    texts = getattr(extractor, "last_page_texts", {}) or {}
    return "\n\n".join(f"[page {n}]\n{t}" for n, t in sorted(texts.items()))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", default=f"ir-{os.getpid()}")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--wait", action="store_true", help="keep polling for new jobs instead of exiting when the queue is empty")
    args = ap.parse_args(argv)
    settings = load_settings()
    _prepare_env(settings, args.id)
    from ocr_batch.common import run_worker

    run_worker("ir", args.id, process_ir, settings, once=not args.wait, limit=args.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
