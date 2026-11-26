"""Settings of the batch layer. Standard library only (imported by both worker interpreters).

Values come from the process environment, then from ``<repo>/.env.batch`` (git-ignored). Secrets are never logged.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

ROOT = Path(__file__).resolve().parent.parent


def _read_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def _int(env: Dict[str, str], key: str, default: int) -> int:
    try:
        return int(env.get(key) or default)
    except ValueError:
        return default


def _truthy(env: Dict[str, str], key: str, default: bool) -> bool:
    v = env.get(key)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class BatchSettings:
    data_dir: Path
    output_dir: Path
    # source database (READ ONLY use: manifest + cross-check values)
    pg_host: str
    pg_port: int
    pg_database: str
    pg_user: str
    pg_password: str
    # WRITE login used only by `apply` / `apply-schema` (defaults to the read login; a role limited to what the loader touches is better)
    write_pg_user: str
    write_pg_password: str
    # Tomcat file API the backend uploads documents through (the loader stores IR photographs with it)
    tomcat_upload_url: str
    tomcat_api_url: str
    # object store holding the original files (S3-compatible, signed read-only key)
    file_server_base: str
    file_server_access_key: str
    file_server_secret_key: str
    file_server_region: str
    max_file_mb: int
    # workers
    ir_workers: int
    cs_workers: int
    cs_python: str
    ir_python: str  # interpreter for the IR workers; needs PaddleOCR to read scanned IR PDFs (the CS environment has it)
    cpu_budget: int  # logical CPUs the whole batch may use; split between workers as OCR threads
    ir_use_vlm: bool  # standard-template mapping with the local model (slow on CPU); default is the fast native path
    cs_use_vlm: bool  # charge-sheet page transcription / structured mapping with the local model (slow on CPU)
    ocr_dpi: int  # resolution scanned pages are rendered at before OCR (the services default to 200)
    max_attempts: int
    stale_after_seconds: int
    job_timeout_seconds: int

    @property
    def jobs_db(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def configured_for_db(self) -> bool:
        return bool(self.pg_user and self.pg_password)

    @property
    def configured_for_files(self) -> bool:
        return bool(self.file_server_access_key and self.file_server_secret_key)


def _default_cs_python() -> str:
    for cand in (
        ROOT / "vendor" / "charge_sheet_ocr" / ".venv" / "Scripts" / "python.exe",
        ROOT.parent / "CHARGE_SHEET_OCR" / ".venv" / "Scripts" / "python.exe",
        ROOT / "vendor" / "charge_sheet_ocr" / ".venv" / "bin" / "python",
        ROOT.parent / "CHARGE_SHEET_OCR" / ".venv" / "bin" / "python",
    ):
        if cand.is_file():
            return str(cand)
    return ""


def load_settings(overrides: Optional[Dict[str, str]] = None) -> BatchSettings:
    # settings file: ocr_batch/.env.batch (git-ignored by ocr_batch/.gitignore), or <repo>/.env.batch; environment wins
    env: Dict[str, str] = {**_read_env_file(ROOT / ".env.batch"), **_read_env_file(ROOT / "ocr_batch" / ".env.batch"),
                           **os.environ, **(overrides or {})}
    cpus = os.cpu_count() or 4
    data_dir = Path(env.get("BATCH_DATA_DIR") or ROOT / "data" / "batch").resolve()
    return BatchSettings(
        data_dir=data_dir,
        output_dir=Path(env.get("BATCH_OUTPUT_DIR") or ROOT / "output" / "batch").resolve(),
        pg_host=env.get("BATCH_PG_HOST") or env.get("UNIFIED_PG_HOST") or "",
        pg_port=_int(env, "BATCH_PG_PORT", _int(env, "UNIFIED_PG_PORT", 5432)),
        pg_database=env.get("BATCH_PG_DATABASE") or "dopams_cctns_v2",
        pg_user=env.get("BATCH_PG_USER") or env.get("UNIFIED_PG_USER") or "",
        pg_password=env.get("BATCH_PG_PASSWORD") or env.get("UNIFIED_PG_PASSWORD") or "",
        write_pg_user=env.get("BATCH_WRITE_PG_USER") or env.get("BATCH_PG_USER") or env.get("UNIFIED_PG_USER") or "",
        write_pg_password=env.get("BATCH_WRITE_PG_PASSWORD") or env.get("BATCH_PG_PASSWORD") or env.get("UNIFIED_PG_PASSWORD") or "",
        tomcat_upload_url=(env.get("TOMCAT_FILE_UPLOAD_URL") or "").strip(),
        tomcat_api_url=(env.get("TOMCAT_FILE_API_URL") or "").strip().rstrip("/"),
        file_server_base=(env.get("FILE_SERVER_BASE_URL") or "http://192.168.103.106:9000/files/").rstrip("/") + "/",
        file_server_access_key=env.get("FILE_SERVER_ACCESS_KEY") or "",
        file_server_secret_key=env.get("FILE_SERVER_SECRET_KEY") or "",
        file_server_region=env.get("FILE_SERVER_REGION") or "us-east-1",
        max_file_mb=_int(env, "BATCH_MAX_FILE_MB", 60),
        # measured on an i7-14700 (20 cores): scanned pages ~13 s/page overall with 4 OCR workers, ~17.8 with 8 (memory bound)
        ir_workers=_int(env, "BATCH_IR_WORKERS", 2),
        cs_workers=_int(env, "BATCH_CS_WORKERS", 4),
        cs_python=env.get("CS_WORKER_PYTHON") or _default_cs_python(),
        ir_python=env.get("BATCH_IR_PYTHON") or _default_cs_python() or sys.executable,
        cpu_budget=_int(env, "BATCH_CPU_BUDGET", max(2, cpus - 4)),  # keep a few CPUs for the OS, DB reads, model server
        ir_use_vlm=_truthy(env, "BATCH_IR_USE_VLM", False),
        cs_use_vlm=_truthy(env, "BATCH_CS_USE_VLM", False),
        # 300 vs 200 on 6 old scans: same speed, higher engine confidence (0.970 -> 0.980), 31% fewer doubtful lines, and it
        # reads a skewed key line (district / police station) that 200 DPI garbled
        ocr_dpi=_int(env, "BATCH_OCR_DPI", 300),
        max_attempts=_int(env, "BATCH_MAX_ATTEMPTS", 3),
        stale_after_seconds=_int(env, "BATCH_STALE_SECONDS", 1800),
        job_timeout_seconds=_int(env, "BATCH_JOB_TIMEOUT_SECONDS", 1500),
    )
