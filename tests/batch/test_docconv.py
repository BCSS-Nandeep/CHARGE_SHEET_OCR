"""Legacy .doc -> .docx conversion via LibreOffice: command shape, temp-file cleanup, error classification.

No real LibreOffice is needed here: ``subprocess.run`` is replaced with a fake that mimics its CLI contract (writes
``<outdir>/<stem>.docx``). The real binary is only ever exercised manually / in an environment that has it installed.
"""

import subprocess
from pathlib import Path

import pytest

from ocr_batch import docconv
from ocr_batch.fileserver import FileServerError


def _fake_run_that_writes_output(content: bytes):
    def run(cmd, **kwargs):
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        src = Path(cmd[-1])
        (outdir / (src.stem + ".docx")).write_bytes(content)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    return run


def test_converts_bytes_and_removes_its_temp_directory_afterwards(monkeypatch, tmp_path):
    monkeypatch.setattr(docconv.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(docconv.subprocess, "run", _fake_run_that_writes_output(b"PK\x03\x04 fake docx"))
    monkeypatch.setattr(docconv, "find_soffice", lambda explicit=None: "/fake/soffice")

    out = docconv.convert_doc_to_docx(b"\xd0\xcf\x11\xe0 legacy word bytes")
    assert out == b"PK\x03\x04 fake docx"
    assert list(tmp_path.iterdir()) == []   # the private per-call temp dir (input.doc, lo_profile, ...) is gone


def test_each_call_gets_its_own_profile_so_concurrent_conversions_do_not_collide(monkeypatch, tmp_path):
    seen_profiles = []

    def run(cmd, **kwargs):
        seen_profiles.append(next(a for a in cmd if a.startswith("-env:UserInstallation=")))
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / "input.docx").write_bytes(b"ok")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(docconv.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(docconv.subprocess, "run", run)
    monkeypatch.setattr(docconv, "find_soffice", lambda explicit=None: "/fake/soffice")
    docconv.convert_doc_to_docx(b"a")
    docconv.convert_doc_to_docx(b"b")
    assert len(set(seen_profiles)) == 2     # a fresh, distinct profile directory every time


def test_a_missing_soffice_is_a_clear_non_retryable_error(monkeypatch):
    monkeypatch.setattr(docconv, "find_soffice", lambda explicit=None: None)
    with pytest.raises(FileServerError, match="LibreOffice") as exc:
        docconv.convert_doc_to_docx(b"data")
    assert exc.value.retryable is False and exc.value.code == "no_soffice"


def test_a_nonzero_exit_or_missing_output_is_not_retried(monkeypatch, tmp_path):
    monkeypatch.setattr(docconv.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(docconv, "find_soffice", lambda explicit=None: "/fake/soffice")

    def run(cmd, **kwargs):  # exits non-zero AND writes nothing
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"soffice: corrupt document")

    monkeypatch.setattr(docconv.subprocess, "run", run)
    with pytest.raises(FileServerError, match="corrupt document") as exc:
        docconv.convert_doc_to_docx(b"data")
    assert exc.value.retryable is False and exc.value.code == "convert_failed"
    assert list(tmp_path.iterdir()) == []   # still cleaned up even on failure


def test_a_timeout_is_retryable_the_rest_are_not(monkeypatch, tmp_path):
    monkeypatch.setattr(docconv.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(docconv, "find_soffice", lambda explicit=None: "/fake/soffice")

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(docconv.subprocess, "run", timeout)
    with pytest.raises(FileServerError, match="timed out") as exc:
        docconv.convert_doc_to_docx(b"data", timeout=5)
    assert exc.value.retryable is True and exc.value.code == "convert_timeout"

    def broken(cmd, **kwargs):
        raise OSError("exec format error")

    monkeypatch.setattr(docconv.subprocess, "run", broken)
    with pytest.raises(FileServerError, match="could not run LibreOffice") as exc:
        docconv.convert_doc_to_docx(b"data")
    assert exc.value.retryable is False and exc.value.code == "convert_failed"


def test_find_soffice_accepts_an_explicit_path_only_when_it_exists_else_falls_back_to_the_usual_locations(tmp_path):
    real = tmp_path / "soffice.exe"
    real.write_bytes(b"")
    assert docconv.find_soffice(str(real)) == str(real)
    assert docconv.find_soffice(str(tmp_path / "nope.exe")) != str(tmp_path / "nope.exe")  # falls back, not the bad path
