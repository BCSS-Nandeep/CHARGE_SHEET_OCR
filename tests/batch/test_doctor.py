import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ocr_batch import doctor, fileserver, manifest
from ocr_batch.config import load_settings


def test_worker_suggestion_follows_cpu_and_ram():
    assert doctor.suggest_workers(28, 32) == (2, 4)    # the test PC (28 logical CPUs): 4 OCR workers were the fastest
    assert doctor.suggest_workers(4, 7) == (2, 1)       # a small server: one OCR worker
    assert doctor.suggest_workers(64, 8) == (2, 4)      # RAM-bound: (8-2)/1.5 = 4
    assert doctor.suggest_workers(16, None) == (2, 2)   # RAM unknown: CPU decides


def test_doctor_reports_missing_interpreters_and_keys_without_touching_a_database(tmp_path):
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o"),
                       "BATCH_IR_PYTHON": str(tmp_path / "no_such_python"), "CS_WORKER_PYTHON": str(tmp_path / "no_such_python")})
    lines = []
    code = doctor.run(s, deep=False, log=lines.append)
    text = "\n".join(lines)
    assert code == 1 and "NOT READY" in text
    assert "[FAIL] IR worker interpreter" in text and "[FAIL] charge-sheet worker interpreter" in text
    assert "[FAIL] database" in text  # no credentials configured: it refuses before connecting anywhere
    assert "[FAIL] file server key" in text
    assert (tmp_path / "d").is_dir() and not (tmp_path / "d" / ".write_test").exists()  # cleaned its probe file


# ---------------------------------------------------------------------------------------------------------------------
# MinIO checks
# ---------------------------------------------------------------------------------------------------------------------
class _Stub(BaseHTTPRequestHandler):
    status = 200

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.send_response(type(self).status)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _doctor_text(tmp_path, status, **env):
    handler = type("H", (_Stub,), {"status": status})
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o"),
                           "BATCH_IR_PYTHON": str(tmp_path / "no_such_python"), "CS_WORKER_PYTHON": str(tmp_path / "no_such_python"),
                           "FILE_SERVER_BASE_URL": f"http://127.0.0.1:{srv.server_port}/files/", "FILE_SERVER_ACCESS_KEY": "a",
                           "FILE_SERVER_SECRET_KEY": "b", "FILE_SERVER_CLIENT": "urllib", **env})
        lines = []
        doctor.run(s, deep=False, log=lines.append)
        return "\n".join(lines)
    finally:
        srv.shutdown()


def test_doctor_names_the_minio_endpoint_and_confirms_the_bucket(tmp_path):
    text = _doctor_text(tmp_path, 200)
    assert "[ok  ] MinIO endpoint: http://127.0.0.1:" in text and "bucket 'files'" in text
    assert "[ok  ] MinIO bucket" in text and "[WARN] MinIO client: built-in read-only client" in text
    assert "[WARN] file read: not tried: run with --deep" in text


def test_a_key_that_cannot_head_the_bucket_is_only_a_warning_but_a_dead_endpoint_is_not(tmp_path):
    forbidden = _doctor_text(tmp_path, 403)
    assert "[WARN] MinIO bucket: HEAD bucket is not allowed for this key" in forbidden and "[FAIL] MinIO bucket" not in forbidden
    assert "[FAIL] MinIO bucket" in _doctor_text(tmp_path, 500)


def test_doctor_reports_when_automatic_loading_is_half_switched_on(tmp_path):
    text = _doctor_text(tmp_path, 200, BATCH_AUTO_PERSIST="yes")
    assert "[WARN] auto-persist: BATCH_AUTO_PERSIST=yes but BATCH_ALLOW_DB_WRITES is not 'yes'" in text
    both = _doctor_text(tmp_path, 200, BATCH_AUTO_PERSIST="yes", BATCH_ALLOW_DB_WRITES="yes", BATCH_WRITE_PG_USER="", BATCH_PG_USER="")
    assert "[ok  ] auto-persist" in both and "[FAIL] database write login" in both
    assert "[WARN] photograph upload: no target" in both
    ready = _doctor_text(tmp_path, 200, BATCH_AUTO_PERSIST="yes", BATCH_ALLOW_DB_WRITES="yes", BATCH_PG_USER="u", BATCH_PG_PASSWORD="p",
                         MINIO_UPLOAD_ACCESS_KEY="x", MINIO_UPLOAD_SECRET_KEY="y")
    assert "[ok  ] database write login" in ready and "[ok  ] photograph upload: MinIO uploads/" in ready


def test_doctor_checks_that_each_worker_interpreter_reads_a_document_from_memory(tmp_path):
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o"),
                       "BATCH_IR_PYTHON": sys.executable, "CS_WORKER_PYTHON": sys.executable})
    lines = []
    doctor.run(s, deep=False, log=lines.append)
    text = "\n".join(lines)
    assert "[ok  ] IR worker interpreter: documents read from memory: PdfService read 1 page from memory" in text
    assert "[ok  ] charge-sheet worker interpreter: documents read from memory: PdfService read 1 page from memory" in text
    assert "IR worker interpreter: MinIO client" in text and "charge-sheet worker interpreter: MinIO client" in text


class _FakeConn:
    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        pass

    def fetchall(self):
        return [("interrogation/INTERROGATION_REPORT", 3), ("chargesheets/uploadChargeSheet", 2)]

    def rollback(self):
        pass

    def close(self):
        pass


class _FakeStore:
    backend_name = "boto3"

    def __init__(self, settings, retries=None, **_):
        self.settings = settings

    def head_bucket(self):
        pass

    def head_object(self, key):
        return (False, None) if "gone" in key else (True, 20480)

    def get_bytes(self, key, max_bytes):
        if "leaky" in key:  # a worker that wrote the original to disk
            (self.settings.work_dir).mkdir(parents=True, exist_ok=True)
            (self.settings.work_dir / "download.bin").write_bytes(b"%PDF")
        return b"%PDF-1.7 " + b"x" * 100, "ab" * 32


def _deep(tmp_path, monkeypatch, ir_key, cs_key="chargesheets/c.pdf"):
    monkeypatch.setattr(manifest, "connect_readonly", lambda s: _FakeConn())
    monkeypatch.setattr(manifest, "iter_ir_jobs", lambda conn, limit=None, **k: iter([{"source_path": ir_key}]))
    monkeypatch.setattr(manifest, "iter_cs_jobs", lambda conn, limit=None, **k: iter([{"source_path": cs_key}]))
    monkeypatch.setattr(fileserver, "ObjectStore", _FakeStore)
    s = load_settings({"BATCH_DATA_DIR": str(tmp_path / "d"), "BATCH_OUTPUT_DIR": str(tmp_path / "o"), "FILE_SERVER_ACCESS_KEY": "a",
                       "FILE_SERVER_SECRET_KEY": "b", "BATCH_IR_PYTHON": str(tmp_path / "x"), "CS_WORKER_PYTHON": str(tmp_path / "x"),
                       "BATCH_PG_HOST": "h", "BATCH_PG_USER": "u", "BATCH_PG_PASSWORD": "p"})
    lines = []
    doctor.run(s, deep=True, log=lines.append)
    return "\n".join(lines)


def test_deep_check_reads_one_file_per_type_into_memory_and_proves_nothing_was_written(tmp_path, monkeypatch):
    text = _deep(tmp_path, monkeypatch, "interrogations/interrogationreport/a.pdf")
    assert "[ok  ] file read (ir): HEAD 20 KB, GetObject into memory 0 KB, type from the bytes: pdf, sha256 abababababab..." in text
    assert "[ok  ] file read (cs)" in text and "[ok  ] no original on disk: files under" in text and "0 before, 0 after" in text


def test_deep_check_fails_when_the_database_lists_a_file_minio_does_not_have(tmp_path, monkeypatch):
    text = _deep(tmp_path, monkeypatch, "interrogations/interrogationreport/gone.pdf")
    assert "[FAIL] file read (ir): HEAD finds no object for a file the database lists as accessible" in text


def test_deep_check_catches_any_copy_of_an_original_left_on_disk(tmp_path, monkeypatch):
    text = _deep(tmp_path, monkeypatch, "interrogations/interrogationreport/leaky.pdf")
    assert "[FAIL] no original on disk: files under" in text and "0 before, 1 after" in text