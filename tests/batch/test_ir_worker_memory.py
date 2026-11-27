"""The IR worker's own functions on an original that exists only in memory: the OCR stage and the photograph stage."""

import hashlib
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")
docx = pytest.importorskip("docx")
pytest.importorskip("cv2")

from integrations.person_images import extractor  # noqa: E402
from ocr_batch import ir_worker  # noqa: E402
from ocr_batch.common import JobContext  # noqa: E402
from ocr_batch.config import load_settings  # noqa: E402
from ocr_batch.memdoc import MemoryDoc  # noqa: E402
from ocr_batch.stages import DONE, FAILED  # noqa: E402
from tests.person_images.helpers import BLUE, RED, fake_detect, make_docx, make_pdf, make_png  # noqa: E402

META = {"media_id": "M1", "cctns_fir_num": "742/2025", "cctns_ps_name": "Alwal", "cctns_district": "Medchal", "cctns_person_name": "Ravi Kumar"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """The OCR service and the bridge are process-wide: give each test its own and undo them afterwards."""
    import app.services.pdf_service as pdf

    monkeypatch.setattr(pdf, "fitz", fitz)
    monkeypatch.setattr(ir_worker, "_extractor", None)
    monkeypatch.setattr(extractor, "detect_faces", fake_detect)


def _ctx(tmp_path, data: bytes, kind: str) -> JobContext:
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o")})
    return JobContext("M1", "ir", dict(META), MemoryDoc(data, "." + kind), kind, hashlib.sha256(data).hexdigest(), len(data),
                      tmp_path / "o" / "ir" / "job", "ir-t", s)


def test_a_word_report_is_read_from_memory_and_the_photograph_stage_is_separate(tmp_path):
    src = make_docx(tmp_path / "r.docx", images=[make_png(RED, seed=1), make_png(BLUE, seed=2)])
    ctx = _ctx(tmp_path, src.read_bytes(), "docx")
    src.unlink()                                                    # the file is gone: only the buffer is left
    out = ir_worker.process_ir(ctx)
    assert out.state == "done" and out.result["processing"]["pipeline"] == "ir_rules_docx"
    assert out.result["images"] == {"total_found": 0, "unreadable": 0, "saved": [], "dir": "images"}   # OCR stage does not touch photographs
    assert not (ctx.out_dir / "images").exists()
    step = ir_worker.extract_images_ir(ctx, out.result)
    assert step.status == DONE and step.data == {"images": 1}                                         # the red one is a "person", the blue one is not
    saved = out.result["images"]["saved"]
    assert [s["name"] for s in saved] == ["person image.png"] and (ctx.out_dir / "images" / "person image.png").is_file()
    assert out.result["images"]["total_found"] == 2


def test_a_pdf_report_goes_through_the_real_extraction_service_from_memory(tmp_path):
    src = make_pdf(tmp_path / "r.pdf", images=[make_png(RED, seed=3)], text="Interrogation Report of the accused person. " * 12)
    ctx = _ctx(tmp_path, src.read_bytes(), "pdf")
    src.unlink()
    out = ir_worker.process_ir(ctx)
    assert out.state == "done" and out.result["processing"]["pipeline"] == "ir_ocr_pdf" and out.pages == 1
    assert "Interrogation Report" in out.result["raw"]["text"] and out.result["raw"]["lines"]["page_count"] == 1
    step = ir_worker.extract_images_ir(ctx, out.result)
    assert step.status == DONE and len(out.result["images"]["saved"]) == 1


def test_a_second_extraction_adopts_what_the_first_attempt_already_saved(tmp_path):
    ctx = _ctx(tmp_path, make_docx(tmp_path / "r.docx", images=[make_png(RED, seed=4), make_png(RED, seed=5)]).read_bytes(), "docx")
    first = {"images": {}}
    assert ir_worker.extract_images_ir(ctx, first).status == DONE and len(first["images"]["saved"]) == 2
    again = {"images": {}}                                          # a retry after a crash between "saved" and "recorded"
    assert ir_worker.extract_images_ir(ctx, again).status == DONE
    assert [s["name"] for s in again["images"]["saved"]] == ["person image.png", "person image (2).png"]
    assert [s["sha256"] for s in again["images"]["saved"]] == [s["sha256"] for s in first["images"]["saved"]]
    assert sorted(p.name for p in (ctx.out_dir / "images").iterdir()) == ["person image (2).png", "person image.png"]   # nothing overwritten


def test_an_extraction_error_is_a_failed_retryable_stage_not_an_exception(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, make_docx(tmp_path / "r.docx").read_bytes(), "docx")
    monkeypatch.setattr(extractor, "save_person_images", lambda *a, **k: (_ for _ in ()).throw(MemoryError("secret text")))
    step = ir_worker.extract_images_ir(ctx, {"images": {}})
    assert step.status == FAILED and step.retryable and "MemoryError" in step.detail and "secret" not in step.detail


def test_the_worker_environment_switches_off_everything_that_writes_a_copy_of_the_original(tmp_path, monkeypatch):
    import os

    for name in ("DOCLING_ENABLED", "UPLOAD_DIR", "RETENTION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DOCLING_ENABLED", "true")                   # e.g. from a developer's .env
    saved = dict(os.environ)
    try:
        ir_worker._prepare_env(load_settings({"BATCH_DATA_DIR": str(tmp_path / "d")}), "ir-t")
        assert os.environ["DOCLING_ENABLED"] == "false"
    finally:
        os.environ.clear()
        os.environ.update(saved)
