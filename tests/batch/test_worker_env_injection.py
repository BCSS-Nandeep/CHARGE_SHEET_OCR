"""CS workers run under vendor/; OCR_REMOTE must come from repo .env.batch."""

from __future__ import annotations

from pathlib import Path

from ocr_batch.config import apply_worker_service_env, merged_batch_env


def test_apply_worker_service_env_copies_ocr_remote(tmp_path: Path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    # Simulate missing process env; values must still come from files when present.
    monkeypatch.delenv("OCR_REMOTE_URL", raising=False)
    monkeypatch.delenv("OCR_SERVICE_TOKEN", raising=False)
    dest: dict[str, str] = {}
    apply_worker_service_env(dest)
    merged = merged_batch_env()
    if merged.get("OCR_REMOTE_URL"):
        assert dest.get("OCR_REMOTE_URL") == merged["OCR_REMOTE_URL"]
    # Always copies keys that exist in merged files / env
    for key in ("OCR_LANG", "VLM_MODEL", "LLM_MODEL"):
        if key in merged and merged[key]:
            assert dest.get(key) == merged[key]
    assert root.exists()
