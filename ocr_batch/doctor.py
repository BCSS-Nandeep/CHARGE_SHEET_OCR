"""Pre-flight check for a new worker machine:  python -m ocr_batch doctor [--deep]

Checks the interpreters and OCR engine, disk, CPU / RAM (and suggests worker counts), read-only database access and, with
--deep, one real download from the file server per file type. It writes nothing to any database and removes its own temp
files. Exit code 0 = ready, 1 = something that stops the run failed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from ocr_batch import fileserver
from ocr_batch.config import ROOT, BatchSettings

OK, WARN, FAIL = "ok  ", "WARN", "FAIL"
GB_PER_OCR_WORKER = 1.5  # PaddleOCR models + page images; measured about 0.9-1.0 GB resident per worker


def total_ram_gb() -> Optional[float]:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1024 / 1024
    except OSError:
        pass
    try:  # Windows
        import ctypes

        class MEMSTATUS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong), ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = MEMSTATUS()
        st.dwLength = ctypes.sizeof(MEMSTATUS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))  # type: ignore[attr-defined]
        return st.ullTotalPhys / 1024 ** 3
    except Exception:  # noqa: BLE001
        return None


def suggest_workers(cpus: int, ram_gb: Optional[float]) -> Tuple[int, int]:
    """(ir_workers, cs_workers). OCR workers are limited by CPU (one per 6 logical CPUs: 4 workers were fastest on the 20-core /
    28-thread test PC, 8 were slower) and by RAM. IR Word files need almost no CPU, so 2 IR workers always."""
    by_cpu = max(1, cpus // 6)
    by_ram = max(1, int((ram_gb - 2) // GB_PER_OCR_WORKER)) if ram_gb else by_cpu
    return 2, max(1, min(by_cpu, by_ram))


def _run(py: str, code: str, cwd: Path, timeout: int = 120) -> Tuple[bool, str]:
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    try:
        p = subprocess.run([py, "-c", code], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{type(exc).__name__}"
    tail = (p.stdout.strip().splitlines() or p.stderr.strip().splitlines() or [""])[-1][:160]
    return p.returncode == 0, tail


def run(settings: BatchSettings, deep: bool = False, log=print) -> int:
    results: List[Tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str = "") -> None:
        results.append((status, name, detail))
        log(f"[{status}] {name}" + (f": {detail}" if detail else ""))

    py_ver = sys.version.split()[0]
    add(OK if sys.version_info >= (3, 10) else FAIL, "python (runner)", py_ver)

    # interpreters and the OCR engine
    cs_dir = ROOT / "vendor" / "charge_sheet_ocr"
    for label, py, cwd, code in (
        ("IR worker interpreter", settings.ir_python, ROOT,
         "import cv2, docx, pymupdf, pydantic, httpx; import app.ir_standard.schema, app.services.extraction_service; "
         "from integrations.person_images.extractor import save_person_images; import ocr_batch.ir_rules; print('imports ok')"),
        ("charge-sheet worker interpreter", settings.cs_python, cs_dir,
         "import docx, pymupdf, pydantic; import app.services.extraction_service; print('imports ok')"),
    ):
        if not py or not Path(py).exists():
            add(FAIL, label, f"not found ({py or 'not set'}); set BATCH_IR_PYTHON / CS_WORKER_PYTHON")
            continue
        ok, tail = _run(py, code, cwd)
        add(OK if ok else FAIL, label, f"{py} -> {tail}")
    if settings.cs_python and Path(settings.cs_python).exists():
        ok, tail = _run(settings.cs_python, "from app.services.ocr_service import OcrService as O; s=O(); print(s.engine_name(), 'available' if s.is_available() else 'NOT available')", cs_dir)
        add(OK if ok and "NOT" not in tail and "none" not in tail.lower() else FAIL, "OCR engine (PaddleOCR)", tail)

    # machine
    cpus = os.cpu_count() or 1
    ram = total_ram_gb()
    ir_w, cs_w = suggest_workers(cpus, ram)
    add(OK if cpus >= 8 else WARN, "CPU cores", f"{cpus}  (suggested: BATCH_IR_WORKERS={ir_w}, BATCH_CS_WORKERS={cs_w})")
    add(OK if (ram or 0) >= 12 else WARN, "RAM", f"{ram:.0f} GB" if ram else "unknown")
    if settings.cs_workers > cs_w or settings.ir_workers > ir_w + 2:
        add(WARN, "configured workers", f"{settings.ir_workers} IR + {settings.cs_workers} CS is more than this machine suits")
    try:
        settings.output_dir.mkdir(parents=True, exist_ok=True)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(settings.output_dir).free / 1024 ** 3
        add(OK if free >= 50 else (WARN if free >= 15 else FAIL), "free disk for results", f"{free:.0f} GB at {settings.output_dir} (need about 5 GB for results, more for models)")
        probe = settings.data_dir / ".write_test"
        probe.write_text("x"); probe.unlink()
        add(OK, "data / output folders writable", str(settings.data_dir))
    except OSError as exc:
        add(FAIL, "data / output folders", type(exc).__name__)

    # database (read only) and files
    jobs = {}
    conn = None
    try:
        from ocr_batch import manifest

        conn = manifest.connect_readonly(settings)
        add(OK, "database", f"{settings.pg_database} on {settings.pg_host}: read-only session confirmed")
        with conn.cursor() as cur:
            cur.execute("""SELECT attachment_category, count(*) FROM public.media_unified
                           WHERE availability_status::text='VERIFIED_ACCESSIBLE'
                             AND attachment_category IN ('interrogation/INTERROGATION_REPORT','chargesheets/uploadChargeSheet')
                           GROUP BY 1""")
            counts = dict(cur.fetchall())
        add(OK, "files waiting", f"IR documents {counts.get('interrogation/INTERROGATION_REPORT', 0)}, charge sheets {counts.get('chargesheets/uploadChargeSheet', 0)} (court documents are added by the manifest too)")
        if deep:
            for kind, it in (("ir", manifest.iter_ir_jobs), ("cs", manifest.iter_cs_jobs)):
                jobs[kind] = next(iter(it(conn, 1)), None)
    except Exception as exc:  # noqa: BLE001
        add(FAIL, "database", f"{type(exc).__name__}: {str(exc)[:120]}")
    finally:
        if conn is not None:
            try:
                conn.rollback(); conn.close()
            except Exception:  # noqa: BLE001
                pass

    if not settings.configured_for_files:
        add(FAIL, "file server key", "FILE_SERVER_ACCESS_KEY / FILE_SERVER_SECRET_KEY are not set")
    elif deep and jobs:
        for kind, job in jobs.items():
            if not job:
                add(WARN, f"file download ({kind})", "no job to try")
                continue
            tmp = Path(tempfile.mkdtemp(prefix="ocr_doctor_"))
            try:
                size, _ = fileserver.download(settings.file_server_base, job["source_path"], tmp / "f.bin",
                                              settings.file_server_access_key, settings.file_server_secret_key,
                                              settings.file_server_region, max_bytes=settings.max_file_mb * 1024 * 1024, retries=1)
                add(OK, f"file download ({kind})", f"{size // 1024} KB, type detected: {fileserver.detect_kind(tmp / 'f.bin')}")
            except fileserver.FileServerError as exc:
                add(FAIL, f"file download ({kind})", f"{exc} (HTTP 403 = wrong key or signing; the signing code has not been tried against the real server before)")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    elif not deep:
        add(WARN, "file download", "not tried: run with --deep to download one IR and one charge sheet")

    failed = [r for r in results if r[0] == FAIL]
    log("\n" + ("READY: no blocking problem found." if not failed else f"NOT READY: {len(failed)} blocking problem(s) above."))
    return 1 if failed else 0
