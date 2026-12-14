"""Job queue, file-server signing, file-type detection and the worker loop (no OCR, no network, no database)."""

import json
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from ocr_batch import fileserver
from ocr_batch.common import Outcome, run_worker
from ocr_batch.config import load_settings
from ocr_batch.jobs import JobStore


def _settings(tmp_path):
    return load_settings({"BATCH_DATA_DIR": str(tmp_path / "data"), "BATCH_OUTPUT_DIR": str(tmp_path / "out"),
                          "BATCH_MAX_ATTEMPTS": "2"})


def test_manifest_refuses_any_database_but_the_application_one(tmp_path):
    import pytest

    from ocr_batch import manifest

    s = load_settings({"BATCH_DATA_DIR": str(tmp_path), "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p",
                       "BATCH_PG_HOST": "127.0.0.1", "BATCH_PG_DATABASE": "some_other_db"})
    with pytest.raises(RuntimeError, match="works on 'dopams_cctns_v2' only"):
        manifest.connect_readonly(s)  # refuses before opening any connection


def test_every_job_is_claimed_exactly_once_by_parallel_workers(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    store.add_many([{"job_id": f"j{i}", "kind": "ir", "source_path": "x"} for i in range(40)])
    claimed, lock = [], threading.Lock()

    def work(name):
        while (row := store.claim("ir", name, 3)) is not None:
            with lock:
                claimed.append(row["job_id"])

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(claimed) == sorted(f"j{i}" for i in range(40))


def test_adding_the_manifest_again_never_resets_finished_work(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    job = {"job_id": "a", "kind": "cs", "source_path": "p"}
    assert store.add_many([job]) == 1
    row = store.claim("cs", "w", 3)
    store.finish(row["job_id"], "done")
    assert store.add_many([job]) == 0
    assert store.stats()["cs"] == {"done": 1}


def test_retry_then_fail_and_stale_requeue(tmp_path):
    store = JobStore(tmp_path / "jobs.db")
    store.add_many([{"job_id": "a", "kind": "ir", "source_path": "p"}])
    store.claim("ir", "w", 2)
    assert store.retry_or_fail("a", "boom", True, 2) == "pending"  # attempt 1 of 2
    store.claim("ir", "w", 2)
    assert store.retry_or_fail("a", "boom", True, 2) == "failed"  # attempts used up
    assert store.requeue_failed() == 1
    row = store.claim("ir", "w", 2)
    assert row["attempts"] == 1
    assert store.requeue_stale(older_than_seconds=-1, max_attempts=2) == 1  # worker 'died': heartbeat is old enough
    assert store.stats()["ir"] == {"pending": 1}


def test_signing_is_deterministic_and_encodes_the_path():
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    url = "http://files.example:9000/files/interrogations/interrogationreport/ab c"
    u1, h1 = fileserver.sign_get(url, "AK", "SK", "us-east-1", now)
    u2, h2 = fileserver.sign_get(url, "AK", "SK", "us-east-1", now)
    assert (u1, h1) == (u2, h2)
    assert u1.endswith("/ab%20c")
    assert h1["x-amz-date"] == "20260102T030405Z"
    assert h1["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/20260102/us-east-1/s3/aws4_request, SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=")
    _, other = fileserver.sign_get(url, "AK", "OTHER", "us-east-1", now)
    assert other["Authorization"] != h1["Authorization"]


def test_file_type_is_read_from_the_bytes_not_the_name(tmp_path):
    pdf = tmp_path / "a.bin"; pdf.write_bytes(b"%PDF-1.7 ...")
    docx = tmp_path / "b.bin"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml", "<w/>")
    xlsx = tmp_path / "c.bin"
    with zipfile.ZipFile(xlsx, "w") as z:
        z.writestr("xl/workbook.xml", "<w/>")
    jpg = tmp_path / "d.bin"; jpg.write_bytes(b"\xff\xd8\xff\xe0 junk")
    doc = tmp_path / "e.bin"; doc.write_bytes(b"\xd0\xcf\x11\xe0 junk")
    assert [fileserver.detect_kind(p) for p in (pdf, docx, xlsx, jpg, doc)] == ["pdf", "docx", "other", "image", "doc"]
    # the same decision from bytes in memory (what the pipeline uses: nothing is written to disk to find out)
    assert [fileserver.detect_kind_bytes(p.read_bytes()) for p in (pdf, docx, xlsx, jpg, doc)] == ["pdf", "docx", "other", "image", "doc"]
    assert fileserver.detect_kind_bytes(b"") == "other" and fileserver.detect_kind_bytes(b"PK\x03\x04 not a zip") == "other"


def test_worker_processes_skips_duplicates_and_unsupported_files(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    a, b, c = tmp_path / "a.pdf", tmp_path / "b.pdf", tmp_path / "c.xlsx"
    a.write_bytes(b"%PDF-1.4 same"); b.write_bytes(b"%PDF-1.4 same")
    with zipfile.ZipFile(c, "w") as z:
        z.writestr("xl/workbook.xml", "<w/>")
    store.add_many([{"job_id": f"local:{n}", "kind": "ir", "source_path": str(p), "source_mode": "local", "meta": {"k": n}}
                    for n, p in (("a", a), ("b", b), ("c", c))])
    seen = []

    def fn(ctx):
        seen.append(ctx.job_id)
        # the original is a memory buffer with the suffix the OCR code asks of a path; there is no file
        assert ctx.file_kind == "pdf" and ctx.doc.suffix == ".pdf" and ctx.data.startswith(b"%PDF") and ctx.meta["k"] in ("a", "b")
        assert not hasattr(ctx, "path") and not list(s.work_dir.rglob("*.*"))
        return Outcome("done", {"processing": {"pipeline": "fake"}}, pages=3, summary={"ok": True})

    run_worker("ir", "ir-test", fn, s, once=True, log=lambda m: None)
    st = store.stats()["ir"]
    assert st == {"done": 1, "duplicate": 1, "unsupported": 1}  # identical bytes are processed once
    assert len(seen) == 1
    done = store.rows(status="done")[0]
    result = json.loads((s.output_dir / done["result_path"] / "result.json").read_text(encoding="utf-8"))
    assert result["schema"] == "ocr_batch_result/1.0" and result["processing"]["pipeline"] == "fake"
    assert result["source"]["detected_kind"] == "pdf" and result["processing"]["worker"] == "ir-test"
    assert not list((s.work_dir / "ir-test").iterdir())  # and no copy of the original was ever made


def test_a_legacy_doc_is_converted_before_ocr_and_the_original_kind_is_still_reported(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    doc = tmp_path / "a.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0 legacy word bytes")
    store.add_many([{"job_id": "local:a", "kind": "cs", "source_path": str(doc), "source_mode": "local"}])
    converted = b"PK\x03\x04 fake docx bytes from the converter"
    calls = []

    def converter(data):
        calls.append(data)
        return converted

    def fn(ctx):
        assert ctx.file_kind == "docx" and ctx.doc.suffix == ".docx" and ctx.data == converted
        return Outcome("done", {"processing": {"pipeline": "fake"}}, pages=1, summary={})

    run_worker("cs", "cs-test", fn, s, once=True, log=lambda m: None, doc_converter=converter)
    assert calls == [doc.read_bytes()]                           # the converter sees the ORIGINAL .doc bytes
    done = store.rows(status="done")[0]
    result = json.loads((s.output_dir / done["result_path"] / "result.json").read_text(encoding="utf-8"))
    assert result["source"]["detected_kind"] == "doc" and result["source"]["converted_from"] == "doc"
    assert result["source"]["sha256"] == __import__("hashlib").sha256(doc.read_bytes()).hexdigest()  # sha is of the ORIGINAL


def test_a_doc_that_cannot_be_converted_is_failed_not_unsupported_so_it_can_be_retried(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    doc = tmp_path / "a.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0 legacy word bytes")
    store.add_many([{"job_id": "local:a", "kind": "cs", "source_path": str(doc), "source_mode": "local"}])

    def converter(data):
        raise fileserver.FileServerError("legacy .doc cannot be read: LibreOffice is not installed", retryable=False, code="no_soffice")

    run_worker("cs", "cs-test", lambda ctx: None, s, once=True, log=lambda m: None, doc_converter=converter)
    row = store.rows()[0]
    assert row["status"] == "failed" and "no soffice" not in (row["error"] or "")  # the message, not the error code, is stored
    assert "LibreOffice is not installed" in row["error"]


def test_a_truly_unreadable_kind_still_ends_as_unsupported_not_failed(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    xlsx = tmp_path / "a.xlsx"
    with zipfile.ZipFile(xlsx, "w") as z:
        z.writestr("xl/workbook.xml", "<w/>")
    store.add_many([{"job_id": "local:a", "kind": "cs", "source_path": str(xlsx), "source_mode": "local"}])
    run_worker("cs", "cs-test", lambda ctx: None, s, once=True, log=lambda m: None,
              doc_converter=lambda data: (_ for _ in ()).throw(AssertionError("must not be called for a non-.doc file")))
    row = store.rows()[0]
    assert row["status"] == "unsupported" and row["detected_kind"] == "other"


def test_a_standalone_image_is_converted_to_a_pdf_and_read(tmp_path):
    """A single photographed/scanned page saved as a plain image (not wrapped in a PDF) reads the same as a PDF
    once converted -- the same up-front-conversion pattern as a legacy .doc -> .docx, just for images."""
    import io

    from PIL import Image

    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    jpg = tmp_path / "a.jpg"
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), color="white").save(buf, format="JPEG")
    jpg.write_bytes(buf.getvalue())
    store.add_many([{"job_id": "local:a", "kind": "ir", "source_path": str(jpg), "source_mode": "local"}])

    def fn(ctx):
        assert ctx.file_kind == "pdf" and ctx.doc.suffix == ".pdf" and ctx.data.startswith(b"%PDF")
        return Outcome("done", {"processing": {"pipeline": "fake"}}, pages=1, summary={})

    run_worker("ir", "ir-test", fn, s, once=True, log=lambda m: None)
    done = store.rows(status="done")[0]
    assert done["detected_kind"] == "image"
    result = json.loads((s.output_dir / done["result_path"] / "result.json").read_text(encoding="utf-8"))
    assert result["source"]["detected_kind"] == "image" and result["source"]["converted_from"] == "image"


def test_a_corrupt_image_is_failed_not_unsupported_so_it_can_be_retried(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    jpg = tmp_path / "a.jpg"
    jpg.write_bytes(b"\xff\xd8\xff junk")  # has the JPEG magic bytes but is not a real, decodable image
    store.add_many([{"job_id": "local:a", "kind": "ir", "source_path": str(jpg), "source_mode": "local"}])
    run_worker("ir", "ir-test", lambda ctx: None, s, once=True, log=lambda m: None)
    row = store.rows()[0]
    assert row["status"] == "failed"
    assert "could not convert image to PDF" in (row["error"] or "")


def test_a_crashing_file_is_retried_then_failed_without_stopping_the_worker(tmp_path):
    s = _settings(tmp_path)
    store = JobStore(s.jobs_db)
    bad, good = tmp_path / "bad.pdf", tmp_path / "good.pdf"
    bad.write_bytes(b"%PDF-1.4 bad"); good.write_bytes(b"%PDF-1.4 good")
    store.add_many([{"job_id": "local:bad", "kind": "cs", "source_path": str(bad), "source_mode": "local"},
                    {"job_id": "local:good", "kind": "cs", "source_path": str(good), "source_mode": "local"}])

    def fn(ctx):
        if ctx.job_id.endswith("bad"):
            raise RuntimeError("cannot read page")
        return Outcome("done", {}, pages=1)

    run_worker("cs", "cs-test", fn, s, once=True, log=lambda m: None)
    run_worker("cs", "cs-test", fn, s, once=True, log=lambda m: None)  # second pass picks the retry up
    assert store.stats()["cs"] == {"done": 1, "failed": 1}
    failed = store.rows(status="failed")[0]
    assert failed["error"] == "ocr: RuntimeError: cannot read page" and failed["attempts"] == 2  # the stage that failed is named
    assert (failed["fetch_status"], failed["ocr_status"]) == ("done", "failed")
