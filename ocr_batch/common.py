"""The worker loop shared by the IR worker and the charge-sheet worker. Standard library only.

A worker claims one job at a time, gets the file (file server or local copy), checks what it really is, calls its
``process_fn``, writes ``result.json`` atomically, and records the outcome. Nothing it logs contains document text.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ocr_batch import fileserver
from ocr_batch.config import BatchSettings, load_settings
from ocr_batch.jobs import JobStore

RESULT_SCHEMA = "ocr_batch_result/1.0"


def job_dir_name(job_id: str) -> str:
    h = hashlib.sha1(job_id.encode("utf-8")).hexdigest()
    return f"{h[:2]}/{h[:20]}"


@dataclass
class JobContext:
    job_id: str
    kind: str  # 'ir' | 'cs'
    meta: Dict[str, Any]
    path: Path  # the file, with the right suffix (.pdf / .docx)
    file_kind: str  # 'pdf' | 'docx'
    sha256: str
    size_bytes: int
    out_dir: Path  # <output>/<kind>/<aa>/<hash>/ (created on demand)
    worker: str
    settings: BatchSettings
    progress: Callable[[str], None] = field(default=lambda step: None)


@dataclass
class Outcome:
    state: str  # 'done' | 'failed' | 'unsupported'
    result: Dict[str, Any]
    pages: Optional[int] = None
    summary: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


def write_json_atomic(path: Path, doc: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"), default=str)
    os.replace(tmp, path)


def _safe_error(exc: BaseException) -> str:
    # exception messages from OCR libraries can quote text; keep the type and a short, line-free head only
    msg = " ".join(str(exc).split())[:160]
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _fetch(settings: BatchSettings, job, dest: Path) -> tuple:
    if job["source_mode"] == "local":
        shutil.copyfile(job["source_path"], dest)
        h = hashlib.sha256()
        with open(dest, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return dest.stat().st_size, h.hexdigest()
    if not settings.configured_for_files:
        raise fileserver.FileServerError(
            "FILE_SERVER_ACCESS_KEY / FILE_SERVER_SECRET_KEY are not set", retryable=False)
    return fileserver.download(
        settings.file_server_base, job["source_path"], dest, settings.file_server_access_key,
        settings.file_server_secret_key, settings.file_server_region, max_bytes=settings.max_file_mb * 1024 * 1024)


def run_worker(
    kind: str,
    worker_id: str,
    process_fn: Callable[[JobContext], Outcome],
    settings: Optional[BatchSettings] = None,
    once: bool = True,
    limit: Optional[int] = None,
    log: Callable[[str], None] = print,
) -> int:
    settings = settings or load_settings()
    store = JobStore(settings.jobs_db)
    stop = threading.Event()
    try:
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ValueError, OSError):  # not in the main thread
        pass
    work = settings.work_dir / worker_id
    work.mkdir(parents=True, exist_ok=True)
    handled = 0

    while not stop.is_set():
        if limit is not None and handled >= limit:
            break
        job = store.claim(kind, worker_id, settings.max_attempts)
        if job is None:
            if once:
                break
            time.sleep(5)
            continue
        handled += 1
        job_id = job["job_id"]
        t0 = time.monotonic()
        last_progress = [time.time()]
        beating = threading.Event()

        def beat() -> None:
            while not beating.wait(30):
                # keep the claim alive only while the job is still making progress; a hung page lets it go stale
                if time.time() - last_progress[0] < settings.job_timeout_seconds:
                    store.heartbeat(job_id)

        threading.Thread(target=beat, daemon=True).start()
        dest = work / "download.bin"
        try:
            size, sha = _fetch(settings, job, dest)
            store.set_sha(job_id, sha, size)
            twin = store.find_done_by_sha(sha, job_id)
            if twin:
                store.finish(job_id, "duplicate", sha256=sha, size_bytes=size, seconds=time.monotonic() - t0,
                             summary_json=json.dumps({"duplicate_of": twin}))
                log(f"[{worker_id}] duplicate {job_id[-12:]}")
                continue
            file_kind = fileserver.detect_kind(dest)
            if file_kind not in ("pdf", "docx") or (kind == "ir" and file_kind not in ("pdf", "docx")):
                store.finish(job_id, "unsupported", sha256=sha, size_bytes=size, detected_kind=file_kind,
                             seconds=time.monotonic() - t0, error=f"file type '{file_kind}' is not read by this pipeline")
                log(f"[{worker_id}] unsupported ({file_kind}) {job_id[-12:]}")
                continue
            typed = work / f"input.{file_kind}"
            os.replace(dest, typed)
            rel = job_dir_name(job_id)
            ctx = JobContext(
                job_id=job_id, kind=kind, meta=json.loads(job["meta_json"] or "{}"), path=typed, file_kind=file_kind,
                sha256=sha, size_bytes=size, out_dir=settings.output_dir / kind / rel, worker=worker_id,
                settings=settings,
                progress=lambda step: last_progress.__setitem__(0, time.time()),
            )
            outcome = process_fn(ctx)
            seconds = round(time.monotonic() - t0, 2)
            outcome.result.setdefault("schema", RESULT_SCHEMA)
            outcome.result["job_id"] = job_id
            outcome.result["kind"] = kind
            outcome.result["source"] = {"sha256": sha, "size_bytes": size, "detected_kind": file_kind,
                                        "path": job["source_path"] if job["source_mode"] == "server" else "(local)"}
            outcome.result.setdefault("processing", {})["seconds"] = seconds
            outcome.result["processing"]["worker"] = worker_id
            write_json_atomic(ctx.out_dir / "result.json", outcome.result)
            fields = dict(sha256=sha, size_bytes=size, detected_kind=file_kind, pages=outcome.pages, seconds=seconds,
                          summary_json=json.dumps(outcome.summary, ensure_ascii=False), result_path=f"{kind}/{rel}")
            if outcome.state == "done":
                store.finish(job_id, "done", **fields)
                log(f"[{worker_id}] done {job_id[-12:]} {seconds}s pages={outcome.pages}")
            else:
                store.finish(job_id, outcome.state, error=outcome.error, **fields)
                log(f"[{worker_id}] {outcome.state} {job_id[-12:]} {seconds}s")
        except fileserver.FileServerError as exc:
            status = store.retry_or_fail(job_id, str(exc), exc.retryable, settings.max_attempts)
            log(f"[{worker_id}] download problem -> {status}: {exc}")
        except Exception as exc:  # noqa: BLE001 - a bad file must never stop the worker
            status = store.retry_or_fail(job_id, _safe_error(exc), True, settings.max_attempts)
            log(f"[{worker_id}] error -> {status}: {_safe_error(exc)}")
            if os.environ.get("BATCH_DEBUG"):
                traceback.print_exc()
        finally:
            beating.set()
            for p in work.iterdir():
                try:
                    p.unlink()
                except OSError:
                    pass
    return handled
