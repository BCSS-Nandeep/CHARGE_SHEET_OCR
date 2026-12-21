"""IR worker process: interrogation reports (PDF / DOCX) -> result.json (+ person images).

Run from the repository root with the IR_OCR interpreter:  python -m ocr_batch.ir_worker --id ir-1

Fast path (default): DOCX is read natively and mapped by the rule reader (``ocr_batch.ir_rules``), which feeds the existing
validator; PDF goes through IR_OCR's own text-layer / OCR pipeline and the same rule reader. Set BATCH_IR_USE_VLM=1 to use
the local model for the template mapping instead (slow on a CPU).

The original is never a file here: the loop hands over ``ctx.doc`` (a memory buffer, see ``ocr_batch.memdoc``) and the OCR code
reads it from there. The person photographs are cut out of the same buffer by their own stage (``extract_images_ir``).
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
    from ocr_batch.config import apply_worker_service_env

    work = settings.work_dir / worker_id
    work.mkdir(parents=True, exist_ok=True)
    apply_worker_service_env()
    os.environ["IR_STANDARD_ENABLED"] = "true" if settings.ir_use_vlm else "false"
    os.environ["LLM_ENABLED"] = "true" if settings.ir_use_vlm else os.environ.get("LLM_ENABLED", "false")
    os.environ.setdefault("PPSTRUCTURE_ENABLED", "false")  # the audit found PP-Structure never reaches the fields
    os.environ["DOCLING_ENABLED"] = "false"  # its assist saves a one-page copy of the PDF to a temp file: nothing of the original goes to disk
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
        from ocr_batch.memdoc import install_memory_support

        _extractor = ExtractionService(db=None)
        install_memory_support()  # the PDF service now accepts the in-memory document (no OCR file is edited)
    return _extractor


def process_ir(ctx):
    from ocr_batch import irmap, validate
    from ocr_batch.common import Outcome
    from ocr_batch.ir_rules import is_wrong_document, rule_map_markdown, wrong_document_gate

    settings = ctx.settings
    warnings = []
    payload = None
    raw_text = ""
    pages = None
    raw_doc = None
    ocr_status = "complete"
    pipeline = "ir_rules_docx"

    if settings.ir_use_vlm:
        data = _get_extractor().process(ctx.doc, progress=ctx.progress)
        payload = data.model_dump(mode="json")
        standard = (payload.get("standard_ir")) or None
        pages = len(data.page_summaries)
        ocr_status = data.extraction_status.value
        raw_text = _page_text(_get_extractor())
        pipeline = "ir_vlm"
        if standard is None:
            warnings.append("VLM mapping unavailable; rule reader used")
            warnings.extend(list(data.extraction_warnings or [])[:20])
    else:
        standard = None

    if standard is None:
        if ctx.file_kind == "docx":
            from app.ir_standard.docx_markdown import docx_to_markdown

            ctx.progress("Reading the Word document")
            markdown = docx_to_markdown(ctx.doc)  # a zip reader: it takes the memory buffer as it is
            raw_text = markdown
            standard = rule_map_markdown(markdown, "docx_native", ctx.progress)
        else:
            # VLM path already called ExtractionService once — reuse that result; avoid a second full OCR pass.
            already_processed = settings.ir_use_vlm and payload is not None
            if not already_processed:
                ex = _get_extractor()
                data = ex.process(ctx.doc, progress=ctx.progress)
                payload = data.model_dump(mode="json")
                pages = len(data.page_summaries)
                ocr_status = data.extraction_status.value
                raw_text = _page_text(ex)
                raw_doc = ex.last_raw.model_dump(mode="json")
                warnings.extend(list(data.extraction_warnings)[:20])
                pipeline = "ir_ocr_pdf"
            if ocr_status == "failed" or not (raw_text or "").strip():
                rescued = _vlm_rescue_empty_ocr(ctx, warnings)
                if rescued is not None:
                    standard, raw_text, pages, payload = rescued
                    pipeline = "ir_vlm_empty_ocr_rescue"
                    ocr_status = "partial"
                else:
                    return Outcome(
                        "failed",
                        {
                            "processing": {
                                "pipeline": pipeline or "ir_ocr_pdf",
                                "status": "failed",
                                "pages": pages,
                                "warnings": warnings,
                            }
                        },
                        pages=pages,
                        error="no usable text could be read",
                        summary={"status": "failed"},
                    )
            else:
                standard = rule_map_markdown(raw_text, "pdf_text", ctx.progress)

    # Hard gate: also cover the VLM path, which may not have run the rule reader's section check.
    gate = wrong_document_gate(raw_text)
    if gate and not is_wrong_document(standard):
        standard.setdefault("review_flags", []).append(gate)

    gated = is_wrong_document(standard) or gate is not None
    mapped = irmap.to_ir54(standard, ctx.meta)
    check = validate.cross_check_ir(mapped["ocr_values"], ctx.meta)  # what the REPORT says, against CCTNS
    n_own, n_all = irmap.fields_filled(mapped)

    flag_codes = sorted({f["code"] for f in standard.get("review_flags", []) if isinstance(f, dict) and f.get("code")})
    if gated:
        # Do not treat this as a successful IR extraction: force low confidence and a clear processing gate so
        # load_ir skips IR-54 fills and image stages can no-op. A report row is still written so the media_id
        # is not re-queued forever as "waiting".
        check["confidence"] = "low"
        if "wrong_document_type" not in check.get("flags", []):
            check.setdefault("flags", []).append("wrong_document_type")
        if "wrong_document_type" not in flag_codes:
            flag_codes.append("wrong_document_type")
            flag_codes.sort()
        ocr_status = "rejected_wrong_document_type"
        n_own = 0  # nothing from this file should be counted as filled IR-54 columns

    result = {
        "meta": ctx.meta,
        "processing": {"pipeline": pipeline, "status": ocr_status, "pages": pages, "warnings": warnings,
                       "reader": standard.get("reader", "vlm"), "evidence": "docx_native" if ctx.file_kind == "docx" else "pdf_text",
                       **({"gate": "wrong_document_type"} if gated else {})},
        "raw": {"text": raw_text, "lines": raw_doc},
        "ocr": {"payload": payload},
        "standard_ir": standard,
        "ir54": mapped,
        "validation": {**check, "format_rejected": mapped["rejected"], "review_flags": flag_codes,
                       "columns_from_report": n_own, "columns_possible": n_all},
        # filled in by the images_extract stage (extract_images_ir), which runs on the same in-memory original
        "images": {"total_found": 0, "unreadable": 0, "saved": [], "dir": "images"},
    }
    summary = {"status": ocr_status, "confidence": check["confidence"], "columns_filled": n_own,
               "images": 0, "flags": len(standard.get("review_flags", [])),
               **({"gate": "wrong_document_type"} if gated else {})}
    return Outcome("done", result, pages=pages, summary=summary)


def _image_order(name: str):
    import re

    m = re.search(r" image \((\d+)\)\.", name)
    return (int(m.group(1)) if m else 1, name)


def _adopt_existing_images(images_dir: Path) -> dict:
    """Photographs a previous attempt of THIS job already saved (it stopped before recording that): list them as they are."""
    import hashlib

    from integrations.person_images.extractor import DOCX_EXTS

    saved = []
    for p in sorted((p for p in images_dir.iterdir() if p.suffix.lower() in DOCX_EXTS), key=lambda p: _image_order(p.name)):
        blob = p.read_bytes()
        saved.append({"name": p.name, "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()})
    return {"total": len(saved), "unreadable": 0, "saved": saved}


def extract_images_ir(ctx, result):
    """Stage ``images_extract``: cut the person photographs (faces only) out of the in-memory original into ``<result>/images/``.
    Updates ``result["images"]``; the loop writes ``result.json`` again."""
    from ocr_batch.stages import DONE, FAILED, StepResult

    if (result.get("processing") or {}).get("gate") == "wrong_document_type":
        # gated non-IR: do not spend time cropping faces from a surrender form / notice / etc.
        result["images"] = {"total_found": 0, "unreadable": 0, "saved": [], "dir": "images",
                            "skipped": "wrong_document_type"}
        return StepResult(DONE, data={"images": 0, "skipped": "wrong_document_type"})

    images_dir = ctx.out_dir / "images"
    try:
        from integrations.person_images.extractor import save_person_images

        try:
            images = save_person_images(f"report.{ctx.file_kind}", ctx.data, images_dir, base_name="person")
        except FileExistsError:  # a previous attempt of this job got as far as saving them
            images = _adopt_existing_images(images_dir)
    except Exception as exc:  # noqa: BLE001
        return StepResult(FAILED, f"image extraction failed: {type(exc).__name__}", retryable=True)
    result["images"] = {"total_found": images.get("total", 0), "unreadable": images.get("unreadable", 0),
                        "saved": images.get("saved", []), "dir": "images"}
    return StepResult(DONE, data={"images": len(images.get("saved", []))})


def _page_text(extractor) -> str:
    texts = getattr(extractor, "last_page_texts", {}) or {}
    return "\n\n".join(f"[page {n}]\n{t}" for n, t in sorted(texts.items()))


def _vlm_rescue_empty_ocr(ctx, warnings: list):
    """Last resort for glyph-OCR-empty PDFs: render pages and map via VLM vision.

    Used when Paddle/remote OCR returns no usable text (dark scans, handwriting,
    image-only pages). Returns ``(standard, raw_text, pages, payload)`` or None.
    """
    from app.config import get_settings
    from app.services.ir_standard_service import IrStandardService
    from app.services.pdf_service import PdfService

    app_settings = get_settings()
    if not (app_settings.llm_enabled or app_settings.ir_standard_enabled):
        warnings.append("VLM empty-OCR rescue skipped: LLM/IR_STANDARD disabled")
        return None

    svc = IrStandardService()
    try:
        reason = svc.ready()
        if reason:
            warnings.append(f"VLM empty-OCR rescue unavailable: {reason}")
            return None
        pdf = PdfService(app_settings)
        count = min(pdf.extract(ctx.doc).page_count, app_settings.max_pages)
        if count < 1:
            warnings.append("VLM empty-OCR rescue skipped: PDF has no pages")
            return None
        # Cap rescue cost — full long annexures are expensive; first pages usually hold identity.
        rescue_pages = min(count, int(os.environ.get("VLM_EMPTY_OCR_MAX_PAGES", "8")))
        ctx.progress(f"Glyph OCR empty — VLM rescue on {rescue_pages}/{count} page(s)")
        pngs = []
        for n in range(1, rescue_pages + 1):
            ctx.progress(f"VLM rescue render page {n} of {rescue_pages}")
            pngs.append(pdf.render_page_image(ctx.doc, n, dpi=app_settings.vlm_dpi))
        standard, page_mds = svc.from_pages(pngs, ctx.progress)
    except Exception as exc:  # noqa: BLE001 — keep job failed rather than crash worker
        warnings.append(f"VLM empty-OCR rescue failed: {type(exc).__name__}: {exc}")
        return None
    finally:
        try:
            svc.close()
        except Exception:  # noqa: BLE001
            pass

    raw_text = "\n\n".join(f"[page {n}]\n{md}" for n, md in enumerate(page_mds, start=1))
    if not (raw_text or "").strip() and not standard:
        warnings.append("VLM empty-OCR rescue returned no text")
        return None
    warnings.append(f"VLM empty-OCR rescue used ({rescue_pages} page(s))")
    payload = {
        "standard_ir": standard,
        "extraction_status": "partial",
        "extraction_warnings": list(warnings[-5:]),
        "page_summaries": [
            {"page_number": n, "text_source": "vlm", "page_status": "ocr_ok", "char_count": len(md)}
            for n, md in enumerate(page_mds, start=1)
        ],
    }
    return standard, raw_text, rescue_pages, payload


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", default=f"ir-{os.getpid()}")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--wait", action="store_true", help="keep polling for new jobs instead of exiting when the queue is empty")
    args = ap.parse_args(argv)
    settings = load_settings()
    _prepare_env(settings, args.id)
    from ocr_batch.common import run_worker

    run_worker("ir", args.id, process_ir, settings, once=not args.wait, limit=args.limit, extract_images_fn=extract_images_ir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
