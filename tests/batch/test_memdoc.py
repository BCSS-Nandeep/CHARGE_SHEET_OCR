"""The OCR code reads an original that exists only in memory: same result as from a file, nothing written, no OCR file edited.

Runs the REAL IR_OCR services (text-layer PDF and Word), and the REAL vendored charge-sheet service in its own process."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

fitz = pytest.importorskip("fitz")
docx = pytest.importorskip("docx")

from ocr_batch import memdoc  # noqa: E402
from ocr_batch.memdoc import MemoryDoc  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CS_DIR = ROOT / "vendor" / "charge_sheet_ocr"


@pytest.fixture()
def real_fitz(monkeypatch):
    """The OCR module with the REAL ``fitz`` (whatever an earlier test left installed), put back as it was afterwards."""
    import app.services.pdf_service as pdf

    monkeypatch.setattr(pdf, "fitz", fitz)
    return pdf


@pytest.fixture()
def bridge(real_fitz):
    """Install the bridge for one test (undone afterwards, so no other test sees it)."""
    return memdoc.install_memory_support


def _text_pdf() -> bytes:
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 90), "INTERROGATION REPORT of the accused person", fontsize=12)
    page.insert_text((72, 120), "Name of Accused: Ravi Kumar        Father Name: Suresh", fontsize=11)
    page.insert_text((72, 150), "Police Station: Alwal              Crime No: 742/2025", fontsize=11)
    data = pdf.tobytes()
    pdf.close()
    return data


def _word(path: Path) -> bytes:
    d = docx.Document()
    d.add_paragraph("1. INDIVIDUAL PARTICULARS")
    t = d.add_table(rows=2, cols=3)
    for r, row in enumerate([["1.", "First name", "Ravi Kumar"], ["2.", "Father", "Suresh"]]):
        for c, text in enumerate(row):
            t.cell(r, c).text = text
    d.save(path)
    return path.read_bytes()


def test_a_memory_document_is_a_buffer_with_a_suffix_and_hides_its_content():
    doc = MemoryDoc(b"%PDF-1.4 secret", "pdf")
    assert doc.suffix == ".pdf" and doc.data == b"%PDF-1.4 secret" and doc.getvalue() == doc.data
    assert "secret" not in repr(doc) and "15 bytes" in repr(doc)


def test_the_pdf_service_reads_and_renders_from_memory_exactly_like_from_a_file(bridge, tmp_path):
    bridge()
    from app.services.pdf_service import PdfService

    data = _text_pdf()
    on_disk = tmp_path / "ref.pdf"
    on_disk.write_bytes(data)
    before = sorted(p.name for p in tmp_path.iterdir())
    svc = PdfService()
    mem, ref = svc.extract(MemoryDoc(data, ".pdf")), svc.extract(on_disk)
    assert mem.page_count == ref.page_count == 1
    assert [p.text for p in mem.pages] == [p.text for p in ref.pages] and "Ravi Kumar" in mem.pages[0].text
    assert svc.render_page_image(MemoryDoc(data, ".pdf"), 1) == svc.render_page_image(on_disk, 1)  # same page image
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # nothing written


def test_the_bridge_is_idempotent_and_still_opens_real_paths_and_new_documents(bridge, tmp_path):
    assert bridge() == ["app.services.pdf_service"]
    assert bridge() == []  # already installed: nothing patched twice
    import app.services.pdf_service as pdf_mod

    p = tmp_path / "x.pdf"
    p.write_bytes(_text_pdf())
    with pdf_mod.fitz.open(p) as doc:           # a real path goes straight through
        assert len(doc) == 1
    with pdf_mod.fitz.open() as blank:           # fitz.open() with no argument still makes a new document
        assert len(blank) == 0
    assert pdf_mod.fitz.Matrix(2, 2) is not None  # everything else is forwarded to the real module


def test_without_the_bridge_a_memory_document_is_refused_loudly_not_written_to_disk(real_fitz, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="Unable to open PDF"):
        real_fitz.PdfService().extract(MemoryDoc(_text_pdf(), ".pdf"))
    assert not list(tmp_path.iterdir())


def test_word_files_are_read_from_memory_by_the_unchanged_readers(tmp_path):
    from app.ir_standard.docx_markdown import docx_to_markdown

    data = _word(tmp_path / "ir.docx")
    assert docx_to_markdown(MemoryDoc(data, ".docx")) == docx_to_markdown(tmp_path / "ir.docx")
    assert "Ravi Kumar" in docx_to_markdown(MemoryDoc(data, ".docx"))


def test_the_whole_ir_extraction_gives_the_same_result_from_memory_as_from_a_file(bridge, tmp_path, fixtures_dir):
    bridge()
    from app.services.extraction_service import ExtractionService

    for source in (fixtures_dir / "sample_01_digital_standard.pdf", None):
        if source is None:  # a Word report goes through the DOCX reader of the same service
            word = tmp_path / "ir.docx"
            _word(word)
            source = word
        data = source.read_bytes()
        from_file = ExtractionService(db=None).process(source).model_dump(exclude={"extracted_at"})
        from_memory = ExtractionService(db=None).process(MemoryDoc(data, source.suffix)).model_dump(exclude={"extracted_at"})
        assert from_memory == from_file
        assert from_memory["extraction_status"] != "failed" and from_memory["page_summaries"]


def test_the_vendored_charge_sheet_service_reads_from_memory_in_its_own_process(fixtures_dir, tmp_path):
    """The vendored snapshot has its own ``app`` package, so it runs in a separate interpreter (as the batch worker does)."""
    word_path = tmp_path / "cs.docx"
    _word(word_path)   # a real DOCX built in THIS process (python-docx); the subprocess only reads its bytes
    script = (
        "import json\n"
        "from pathlib import Path\n"
        "from ocr_batch.memdoc import MemoryDoc, verify_memory_support\n"
        "line = verify_memory_support()\n"
        "from app.services.extraction_service import ExtractionService\n"
        f"src = Path({str(fixtures_dir / 'sample_01_digital_standard.pdf')!r}); data = src.read_bytes()\n"
        "a = ExtractionService(db=None).process(src).model_dump(mode='json', exclude={'extracted_at'})\n"
        "b = ExtractionService(db=None).process(MemoryDoc(data, '.pdf')).model_dump(mode='json', exclude={'extracted_at'})\n"
        # the charge-sheet worker's own functions, with everything a worker imports in this interpreter (no IR ``app`` here)
        "import ocr_batch.persist, ocr_batch.apply, ocr_batch.common as common\n"
        "from ocr_batch import cs_worker\n"
        "from ocr_batch.config import load_settings\n"
        "s = load_settings({'BATCH_DATA_DIR': 'unused'})\n"
        "ctx = common.JobContext('J', 'cs', {'cctns_fir_num': '1/2019'}, MemoryDoc(data, '.pdf'), 'pdf', 'x', len(data), Path('unused'), 'w', s)\n"
        "out = cs_worker.process_cs(ctx)\n"
        f"wdata = Path({str(word_path)!r}).read_bytes()\n"
        "word = cs_worker.process_cs(common.JobContext('J2', 'cs', {}, MemoryDoc(wdata, '.docx'), 'docx', 'y', len(wdata), Path('unused'), 'w', s))\n"
        "jpg = cs_worker.process_cs(common.JobContext('J3', 'cs', {}, MemoryDoc(b'\\xff\\xd8\\xff junk', '.jpg'), 'image', 'z', 10, Path('unused'), 'w', s))\n"
        "print(json.dumps({'same': a == b, 'fields': len(b['fields']), 'status': b['extraction_status'], 'check': line,\n"
        "                  'worker': [out.state, out.pages, sorted(out.result)],\n"
        "                  'word': [word.state, (word.result.get('raw') or {}).get('text', '')],\n"
        "                  'jpg': [jpg.state, jpg.error]}))\n"
    )
    # exactly how the runner starts a charge-sheet worker: the vendored folder is the working directory (its ``app`` wins),
    # the repository root is on PYTHONPATH (for ``ocr_batch``)
    env = {**os.environ, "PYTHONPATH": str(ROOT), "OCR_ENABLED": "false", "VLM_ENABLED": "false", "DOCLING_ENABLED": "false",
           "PPSTRUCTURE_ENABLED": "false", "ENABLE_AUTH": "false", "PYTHONIOENCODING": "utf-8"}
    run = subprocess.run([sys.executable, "-c", script], cwd=str(CS_DIR), env=env, capture_output=True, text=True, timeout=300)
    if run.returncode != 0 and "ModuleNotFoundError" in run.stderr:
        pytest.skip("the vendored service's dependencies are not installed in this interpreter: " + run.stderr.strip().splitlines()[-1])
    assert run.returncode == 0, run.stderr[-800:]
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert out["same"] is True and out["fields"] > 0 and out["status"] != "failed"
    assert "from memory" in out["check"]
    state, pages, keys = out["worker"]                                   # process_cs ran on the in-memory original
    assert state == "done" and pages >= 1 and {"raw", "ocr", "keys", "validation"} <= set(keys)
    assert out["word"][0] == "done" and "Ravi Kumar" in out["word"][1]    # a Word charge sheet is now read natively, from memory
    assert out["jpg"][0] == "unsupported" and "PDF or DOCX only" in out["jpg"][1]   # a truly unreadable kind is still refused up front
