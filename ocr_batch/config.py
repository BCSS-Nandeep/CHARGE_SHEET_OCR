"""Settings of the batch layer. Standard library only (imported by both worker interpreters).

Values come from the process environment, then from ``<repo>/.env.batch`` (git-ignored). Secrets are never logged.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_FILE_SERVER_BASE = "http://192.168.103.106:9000/files/"
DEFAULT_BUCKET = "files"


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


def merged_batch_env() -> Dict[str, str]:
    """``.env`` + ``.env.batch`` then process env (process wins). Used by workers/runner."""
    return {
        **_read_env_file(ROOT / ".env"),
        **_read_env_file(ROOT / ".env.batch"),
        **_read_env_file(ROOT / "ocr_batch" / ".env.batch"),
        **{k: v for k, v in os.environ.items() if isinstance(v, str)},
    }


# Keys the IR/CS app Settings must see even when the worker cwd is vendor/ (no local .env).
_WORKER_ENV_KEYS = (
    "OCR_ENABLED",
    "OCR_LANG",
    "OCR_DPI",
    "OCR_MIN_TEXT_CHARS",
    "OCR_REMOTE_URL",
    "OCR_SERVICE_TOKEN",
    "OCR_REMOTE_TIMEOUT_SECONDS",
    "OCR_ACCEPT_MIN_CONFIDENCE",
    "OCR_ENABLE_MKLDNN",
    "PPSTRUCTURE_ENABLED",
    "DOCLING_ENABLED",
    "VL_ENABLED",
    "VLM_ENABLED",
    "VLM_BASE_URL",
    "VLM_MODEL",
    "VLM_API_KEY",
    "VLM_TRANSCRIBE_ENGINE",
    "VLM_FALLBACK_ENGINE",
    "VLM_TIMEOUT_SECONDS",
    "VLM_CONNECT_TIMEOUT_SECONDS",
    "VLM_MAX_RETRIES",
    "VLM_TRANSCRIBE_MAX_TOKENS",
    "VLM_MAP_MAX_TOKENS",
    "VLM_MAX_IMAGE_SIDE",
    "VLM_ABORT_AFTER_FAILURES",
    "VLM_DOCUMENT_BUDGET_SECONDS",
    "LLM_ENABLED",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_API_KEY",
    "LLM_ALLOW_EXTERNAL",
    "IR_STANDARD_ENABLED",
    "VLM_PAGE_MAX_TOKENS",
    "VLM_SECTION_MAX_TOKENS",
    "VLM_DPI",
    "NETWORK_ALLOWLIST",
    "ALLOW_EXTERNAL_NETWORK",
    "OFFLINE_MODE",
)


def apply_worker_service_env(dest: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Copy OCR/VLM/LLM settings from batch env files into ``dest`` (default: os.environ).

    Charge-sheet workers run with cwd ``vendor/charge_sheet_ocr``, so pydantic's
    relative ``env_file=.env`` does not see the repo root ``.env`` / ``.env.batch``.
    Without this, ``OCR_REMOTE_URL`` and ``VLM_BASE_URL`` stay empty and scanned
    PDFs fail in under a second with ``no usable text``.
    """
    target = dest if dest is not None else os.environ
    merged = merged_batch_env()
    for key in _WORKER_ENV_KEYS:
        if key in merged and merged[key] != "":
            target[key] = merged[key]
    return target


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


def _float(env: Dict[str, str], key: str, default: float) -> float:
    try:
        return float(env.get(key) or default)
    except ValueError:
        return default


def parse_file_server_base(base: str) -> Tuple[str, str, str]:
    """``http://host:9000/files/`` -> (``http://host:9000``, ``files``, ``''``): endpoint, bucket and the key prefix (what
    the base URL carries below the bucket, normally nothing). The backend builds URLs as ``base + relative_path``."""
    parts = urllib.parse.urlsplit(base.strip())
    endpoint = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""
    segments = [s for s in parts.path.split("/") if s]
    bucket = segments[0] if segments else ""
    prefix = "/".join(segments[1:])
    return endpoint, bucket, (prefix + "/" if prefix else "")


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
    # --- MinIO (the S3-compatible object store that holds the originals) ---------------------------------------------
    minio_endpoint: str = ""        # http://host:9000   (MINIO_ENDPOINT_URL, else taken from FILE_SERVER_BASE_URL)
    minio_bucket: str = DEFAULT_BUCKET   # MINIO_BUCKET, else the first path segment of FILE_SERVER_BASE_URL
    minio_key_prefix: str = ""      # anything FILE_SERVER_BASE_URL carries below the bucket (normally empty)
    minio_upload_access_key: str = ""    # write key for photographs: PutObject/GetObject on uploads/* only
    minio_upload_secret_key: str = ""
    soffice_path: str = ""          # BATCH_SOFFICE_PATH: LibreOffice binary, for legacy .doc -> .docx conversion; "" = auto-detect
    file_client: str = "auto"       # 'auto' (boto3 when installed) | 'boto3' | 'urllib' (read-only fallback)
    file_server_timeout: float = 60.0
    file_server_retries: int = 3
    # --- automation --------------------------------------------------------------------------------------------------
    auto_persist: bool = False      # BATCH_AUTO_PERSIST: workers load their own results (also needs allow_db_writes)
    allow_db_writes: bool = False   # BATCH_ALLOW_DB_WRITES=yes in .env.batch (the process environment counts too)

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
        """The READ key for GetObject on the originals."""
        return bool(self.file_server_access_key and self.file_server_secret_key)

    @property
    def configured_for_uploads(self) -> bool:
        """The separate key that may PutObject photographs under ``uploads/``."""
        return bool(self.minio_upload_access_key and self.minio_upload_secret_key)

    @property
    def auto_persist_enabled(self) -> bool:
        """Workers write to the database only when BOTH switches are on (the second is the kill switch)."""
        return bool(self.auto_persist and self.allow_db_writes)

    @property
    def image_upload_target(self) -> str:
        """Where extracted photographs are stored: 'minio' (preferred), 'tomcat' (legacy fallback) or '' (nowhere yet)."""
        if self.configured_for_uploads:
            return "minio"
        return "tomcat" if self.tomcat_upload_url else ""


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
    # settings: <repo>/.env, then .env.batch / ocr_batch/.env.batch; process environment wins
    env: Dict[str, str] = {**merged_batch_env(), **(overrides or {})}
    cpus = os.cpu_count() or 4
    data_dir = Path(env.get("BATCH_DATA_DIR") or ROOT / "data" / "batch").resolve()
    base = (env.get("FILE_SERVER_BASE_URL") or DEFAULT_FILE_SERVER_BASE).strip().rstrip("/") + "/"
    base_endpoint, base_bucket, base_prefix = parse_file_server_base(base)
    # READ key: the one the DOPAMS backend uses (FILE_SERVER_*). The ETL's MINIO_* key can write to the whole bucket, so it is
    # used for reading only when you state that this particular key is read-only.
    read_key, read_secret = env.get("FILE_SERVER_ACCESS_KEY") or "", env.get("FILE_SERVER_SECRET_KEY") or ""
    if not (read_key and read_secret) and _truthy(env, "MINIO_KEY_IS_READ_ONLY", False):
        read_key, read_secret = env.get("MINIO_ACCESS_KEY") or "", env.get("MINIO_SECRET_KEY") or ""
    client = (env.get("FILE_SERVER_CLIENT") or "auto").strip().lower()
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
        file_server_base=base,
        file_server_access_key=read_key,
        file_server_secret_key=read_secret,
        file_server_region=env.get("FILE_SERVER_REGION") or env.get("MINIO_REGION") or "us-east-1",
        max_file_mb=_int(env, "BATCH_MAX_FILE_MB", 60),
        minio_endpoint=(env.get("MINIO_ENDPOINT_URL") or base_endpoint).strip().rstrip("/"),
        minio_bucket=(env.get("MINIO_BUCKET") or base_bucket or DEFAULT_BUCKET).strip(),
        minio_key_prefix=base_prefix,
        minio_upload_access_key=env.get("MINIO_UPLOAD_ACCESS_KEY") or "",
        minio_upload_secret_key=env.get("MINIO_UPLOAD_SECRET_KEY") or "",
        soffice_path=(env.get("BATCH_SOFFICE_PATH") or "").strip(),
        file_client=client if client in ("auto", "boto3", "urllib") else "auto",
        file_server_timeout=_float(env, "FILE_SERVER_TIMEOUT_SECONDS", 60.0),
        file_server_retries=max(1, _int(env, "FILE_SERVER_RETRIES", 3)),
        auto_persist=_truthy(env, "BATCH_AUTO_PERSIST", False),
        allow_db_writes=(env.get("BATCH_ALLOW_DB_WRITES") or "").strip().lower() == "yes",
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
