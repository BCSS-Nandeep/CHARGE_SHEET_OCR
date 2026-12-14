"""The worker loop shared by the IR worker and the charge-sheet worker. Standard library only.

A worker claims one job at a time and takes it through its stages (``ocr_batch.stages``), recording each stage on its own:

    fetch      GetObject from MinIO straight into memory (no file is written; ``BATCH_MAX_FILE_MB`` caps it)
    ocr        the OCR code reads the document from that memory buffer; ``result.json`` is written atomically
               (a legacy ``.doc`` is converted to ``.docx`` first, via LibreOffice -- ``ocr_batch.docconv`` -- the one place in
               this pipeline that writes original bytes to disk, in a private temp directory removed before it returns)
    images_extract (IR)   the person photographs are cut out of the same buffer into ``images/``
    ocr_persist           with BATCH_AUTO_PERSIST=yes and BATCH_ALLOW_DB_WRITES=yes: ``result.json`` is loaded into the database
    images_upload / images_db (IR)   the photograph is stored in MinIO (``uploads/``) and recorded

A job that is claimed again resumes at its first unsettled stage: when only the database step failed, the original is NOT
fetched again and not OCR-ed again; it is loaded from ``result.json``. Nothing it logs contains document text.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from ocr_batch import fileserver
from ocr_batch import stages as S
from ocr_batch.config import BatchSettings, load_settings
from ocr_batch.jobs import JobStore
from ocr_batch.memdoc import MemoryDoc
from ocr_batch.stages import StepResult

RESULT_SCHEMA = "ocr_batch_result/1.0"


def job_dir_name(job_id: str) -> str:
    h = hashlib.sha1(job_id.encode("utf-8")).hexdigest()
    return f"{h[:2]}/{h[:20]}"


@dataclass
class JobContext:
    job_id: str
    kind: str  # 'ir' | 'cs'
    meta: Dict[str, Any]
    doc: MemoryDoc  # the ORIGINAL, in memory: hand this to the OCR code where it expects a path
    file_kind: str  # 'pdf' | 'docx'
    sha256: str
    size_bytes: int
    out_dir: Path  # <output>/<kind>/<aa>/<hash>/ (created on demand)
    worker: str
    settings: BatchSettings
    progress: Callable[[str], None] = field(default=lambda step: None)

    @property
    def data(self) -> bytes:
        """The original's bytes (for code that takes bytes, e.g. the person-image extractor)."""
        return self.doc.getvalue()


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


def _fetch(settings: BatchSettings, job, object_store: Optional[fileserver.ObjectStore] = None) -> Tuple[bytes, str]:
    """The original as ``(bytes, sha256)``. From MinIO for server jobs (``source_path`` is the object key); a local test file
    (``add-local``) is read into memory the same way. Nothing is copied to disk."""
    max_bytes = settings.max_file_mb * 1024 * 1024
    if job["source_mode"] == "local":
        try:
            path = Path(job["source_path"])
            if path.stat().st_size > max_bytes:
                raise fileserver.FileServerError(f"file larger than {settings.max_file_mb} MB", retryable=False)
            data = path.read_bytes()
        except OSError:
            raise fileserver.FileServerError("local file cannot be read", retryable=False) from None
        if not data:
            raise fileserver.FileServerError("empty file", retryable=False)
        return data, hashlib.sha256(data).hexdigest()
    if not settings.configured_for_files:
        raise fileserver.FileServerError("FILE_SERVER_ACCESS_KEY / FILE_SERVER_SECRET_KEY are not set", retryable=False)
    key = fileserver.normalize_key(job["source_path"])
    if key is None:  # e.g. a disk path from an old manifest: never an object key
        raise fileserver.FileServerError("the stored path is not a MinIO object key", retryable=False)
    return (object_store or fileserver.open_store(settings)).get_bytes(key, max_bytes)


class _Run:
    """One claimed job, taken through its stages."""

    def __init__(self, jobs: JobStore, settings: BatchSettings, kind: str, worker_id: str, job, process_fn, extract_images_fn,
                 persister, object_store, log, touch: Callable[[], None], doc_converter: Optional[Callable[[bytes], bytes]] = None):
        self.jobs, self.settings, self.kind, self.worker_id, self.job = jobs, settings, kind, worker_id, job
        self.process_fn, self.extract_images_fn, self.persister = process_fn, extract_images_fn, persister
        self.object_store, self.log, self.touch = object_store, log, touch
        self.doc_converter = doc_converter  # tests inject a fake; production converts via ocr_batch.docconv (LibreOffice)
        self.job_id: str = job["job_id"]
        self.out_dir = settings.output_dir / kind / job_dir_name(self.job_id)
        self.states: Dict[str, str] = S.states_of(job)
        self.failures: Dict[str, Tuple[bool, str]] = {}  # stage -> (retryable, reason) for the stages that failed in THIS run
        self.ctx: Optional[JobContext] = None
        self.result: Optional[Dict[str, Any]] = None
        self.original_kind: Optional[str] = None  # set when the fetched bytes were a legacy .doc or a standalone image, converted before reading
        self.required: Tuple[str, ...] = S.required_stages(kind, settings, job["source_mode"])
        self.settled = False  # True once the job's final status was written by a terminal branch (duplicate / unsupported / failed OCR)
        self.t0 = time.monotonic()

    # -- recording --------------------------------------------------------------------------------------------------
    def _mark(self, stage: str, step: StepResult) -> None:
        self.states[stage] = step.status
        self.jobs.set_stage(self.job_id, stage, step.status, step.detail if step.status == S.FAILED else None)
        if step.status == S.FAILED:
            self.failures[stage] = (step.retryable, step.detail)
            self.log(f"[{self.worker_id}] {stage} failed {self.job_id[-12:]}: {step.detail}")
        self.touch()

    def _remember(self, step: StepResult) -> None:
        """Merge a stage's small, non-personal facts (action taken, counts) into the job's ``persist_json``."""
        if not step.data:
            return
        row = self.jobs.get(self.job_id)
        try:
            known = json.loads((row["persist_json"] if row else None) or "{}")
        except ValueError:
            known = {}
        known.update(step.data)
        self.jobs.update_fields(self.job_id, persist_json=json.dumps(known, ensure_ascii=False))

    def _guard(self, stage: str, fn: Callable[[], StepResult]) -> StepResult:
        try:
            step = fn()
        except fileserver.FileServerError as exc:
            step = StepResult(S.FAILED, str(exc), retryable=exc.retryable)
        except Exception as exc:  # noqa: BLE001 - a bad file must never stop the worker
            step = StepResult(S.FAILED, _safe_error(exc), retryable=True)
            if os.environ.get("BATCH_DEBUG"):
                traceback.print_exc()
        self._mark(stage, step)
        if stage in ("ocr_persist", "images_upload", "images_db"):
            self._remember(step)
        return step

    # -- the original -----------------------------------------------------------------------------------------------
    def _context(self, data: bytes, sha: str, file_kind: str) -> JobContext:
        return JobContext(
            job_id=self.job_id, kind=self.kind, meta=json.loads(self.job["meta_json"] or "{}"),
            doc=MemoryDoc(data, "." + file_kind), file_kind=file_kind, sha256=sha, size_bytes=len(data), out_dir=self.out_dir,
            worker=self.worker_id, settings=self.settings, progress=lambda step: self.touch())

    def _materialize(self, data: bytes) -> Tuple[bytes, str, Optional[str]]:
        """The file kind of ``data``; a legacy ``.doc`` is converted to ``.docx`` first, and a standalone scanned-page
        image is converted to a one-page PDF first -- the kinds this pipeline cannot read as fetched but can still
        read once converted (see ``ocr_batch.docconv`` / ``ocr_batch.imgconv``). Returns ``(data, effective_kind,
        original_kind)``; ``original_kind`` is ``"doc"`` / ``"image"`` when a conversion happened, else None."""
        kind = fileserver.detect_kind_bytes(data)
        if kind == "image":
            from ocr_batch import imgconv

            return imgconv.convert_image_to_pdf(data), "pdf", "image"
        if kind != "doc":
            return data, kind, None
        if self.doc_converter is not None:
            converted = self.doc_converter(data)
        else:
            from ocr_batch import docconv

            converted = docconv.convert_doc_to_docx(data, soffice_path=self.settings.soffice_path or None)
        return converted, "docx", "doc"

    def _reacquire(self) -> JobContext:
        """The original again (a later stage needs its bytes and the extracted files are gone). It must be the same document."""
        data, sha = _fetch(self.settings, self.job, self.object_store)
        expected = ((self.result or {}).get("source") or {}).get("sha256")
        if expected and sha != expected:
            raise fileserver.FileServerError("the original changed since it was read", retryable=False)
        data, file_kind, _original_kind = self._materialize(data)
        return self._context(data, sha, file_kind)

    def _load_result(self) -> Optional[Dict[str, Any]]:
        try:
            with open(self.out_dir / "result.json", encoding="utf-8") as fh:
                result = json.load(fh)
            return result if isinstance(result, dict) else None
        except (OSError, ValueError):
            return None

    # -- the stages -------------------------------------------------------------------------------------------------
    def fetch_and_ocr(self) -> bool:
        """Stages fetch + ocr. Returns True when ``result.json`` is ready for the later stages; otherwise the job is already settled."""
        jobs, job_id, log = self.jobs, self.job_id, self.log
        try:
            data, sha = _fetch(self.settings, self.job, self.object_store)
        except fileserver.FileServerError as exc:
            self._mark("fetch", StepResult(S.FAILED, str(exc), retryable=exc.retryable))
            return False
        size = len(data)
        self._mark("fetch", StepResult(S.DONE))
        jobs.update_fields(job_id, sha256=sha, size_bytes=size)
        twin = jobs.find_done_by_sha(sha, job_id)
        if twin:
            self._mark("ocr", StepResult(S.SKIPPED, "same bytes as another job"))
            jobs.finish(job_id, "duplicate", sha256=sha, size_bytes=size, seconds=time.monotonic() - self.t0,
                        summary_json=json.dumps({"duplicate_of": twin}))
            log(f"[{self.worker_id}] duplicate {job_id[-12:]}")
            self.settled = True
            return False
        try:
            data, file_kind, self.original_kind = self._materialize(data)
        except fileserver.FileServerError as exc:
            self._mark("ocr", StepResult(S.FAILED, str(exc), retryable=exc.retryable))
            return False
        if file_kind not in ("pdf", "docx"):
            reported_kind = self.original_kind or file_kind
            self._mark("ocr", StepResult(S.SKIPPED, f"file type '{reported_kind}'"))
            jobs.finish(job_id, "unsupported", sha256=sha, size_bytes=size, detected_kind=reported_kind,
                        seconds=time.monotonic() - self.t0, error=f"file type '{reported_kind}' is not read by this pipeline")
            log(f"[{self.worker_id}] unsupported ({reported_kind}) {job_id[-12:]}")
            self.settled = True
            return False
        ctx = self.ctx = self._context(data, sha, file_kind)
        del data
        try:
            outcome = self.process_fn(ctx)
        except Exception as exc:  # noqa: BLE001 - a bad file must never stop the worker; the OCR stage is retried as a whole
            if os.environ.get("BATCH_DEBUG"):
                traceback.print_exc()
            self._mark("ocr", StepResult(S.FAILED, _safe_error(exc), retryable=True))
            return False
        seconds = round(time.monotonic() - self.t0, 2)
        outcome.result.setdefault("schema", RESULT_SCHEMA)
        outcome.result["job_id"] = job_id
        outcome.result["kind"] = self.kind
        outcome.result["source"] = {"sha256": sha, "size_bytes": size, "detected_kind": self.original_kind or file_kind,
                                    "path": self.job["source_path"] if self.job["source_mode"] == "server" else "(local)"}
        if self.original_kind:  # a legacy .doc, converted to .docx before process_fn ever saw it
            outcome.result["source"]["converted_from"] = self.original_kind
        outcome.result.setdefault("processing", {})["seconds"] = seconds
        outcome.result["processing"]["worker"] = self.worker_id
        write_json_atomic(self.out_dir / "result.json", outcome.result)
        jobs.update_fields(job_id, sha256=sha, size_bytes=size, detected_kind=self.original_kind or file_kind, pages=outcome.pages,
                           seconds=seconds, summary_json=json.dumps(outcome.summary, ensure_ascii=False),
                           result_path=f"{self.kind}/{job_dir_name(job_id)}")
        if outcome.state == "done":
            self._mark("ocr", StepResult(S.DONE))
            self.result = outcome.result
            log(f"[{self.worker_id}] ocr done {job_id[-12:]} {seconds}s pages={outcome.pages}")
            return True
        self._mark("ocr", StepResult(S.FAILED if outcome.state == "failed" else S.SKIPPED, outcome.error or outcome.state, retryable=False))
        jobs.finish(job_id, outcome.state, error=outcome.error)
        log(f"[{self.worker_id}] {outcome.state} {job_id[-12:]} {seconds}s")
        self.settled = True
        return False

    def images_extract(self) -> None:
        if self.kind != "ir" or self.states["images_extract"] in S.SETTLED:
            return
        if self.extract_images_fn is None:  # a worker without a photograph extractor (tests, other uses of the loop)
            self._mark("images_extract", StepResult(S.SKIPPED, "no image extractor"))
            return

        def run() -> StepResult:
            ctx = self.ctx or self._reacquire()
            step = self.extract_images_fn(ctx, self.result)
            if step.status == S.DONE:
                write_json_atomic(self.out_dir / "result.json", self.result)  # result["images"] now lists the photographs
                if "images" in step.data:
                    row = self.jobs.get(self.job_id)
                    summary = json.loads((row["summary_json"] if row else None) or "{}")
                    summary["images"] = step.data["images"]
                    self.jobs.update_fields(self.job_id, summary_json=json.dumps(summary, ensure_ascii=False))
            return step

        self._guard("images_extract", run)

    def persist(self) -> None:
        if self.persister is None or "ocr_persist" not in self.required or self.states["ocr_persist"] in S.SETTLED:
            return
        self._guard("ocr_persist", lambda: self.persister.persist(self.result))

    def images_to_store(self) -> None:
        """images_upload then images_db (interrogation reports), each as its own stage."""
        if self.persister is None or self.kind != "ir" or "images_upload" not in self.required:
            return
        if self.states["images_extract"] != S.DONE or self.states["ocr_persist"] not in S.SETTLED:
            return  # nothing to upload yet (or no report row to attach it to); the failed stage already says why
        if self.states["images_upload"] not in S.SETTLED and not ((self.result.get("images") or {}).get("saved")):
            for stage in ("images_upload", "images_db"):  # no person photograph in this report: nothing to store, no database call
                self._mark(stage, StepResult(S.SKIPPED, "no_image"))
            self._remember(StepResult(S.SKIPPED, data={"image": "no_image"}))
            return
        if self.states["images_upload"] not in S.SETTLED:
            step = self._guard("images_upload", lambda: self.persister.upload_image(self.result, self.out_dir))
            if step.status == S.SKIPPED:
                self._mark("images_db", StepResult(S.SKIPPED, step.detail))  # nothing was stored, so there is nothing to record
        if self.states["images_upload"] == S.DONE and self.states["images_db"] not in S.SETTLED:
            self._guard("images_db", lambda: self.persister.record_image(self.result, self.out_dir))

    # -- the end ----------------------------------------------------------------------------------------------------
    def execute(self) -> None:
        if self.states["ocr"] == S.DONE:
            self.result = self._load_result()
            if self.result is None:  # the result file is gone: start the file again
                for stage in S.STAGES:
                    self.states[stage] = S.PENDING
                    self.jobs.set_stage(self.job_id, stage, S.PENDING)
            elif self.states["fetch"] not in S.SETTLED:
                self._mark("fetch", StepResult(S.DONE))
        if self.result is None and not self.fetch_and_ocr():
            if not self.settled:  # the fetch itself failed
                self._finish()
            return
        self.images_extract()
        self.persist()
        self.images_to_store()
        self._finish()

    def _finish(self) -> None:
        jobs, job_id = self.jobs, self.job_id
        retryable = bool(self.failures) and all(r for r, _ in self.failures.values())
        status = S.rollup(self.states, self.required, retryable, self.job["attempts"], self.settings.max_attempts)
        seconds = round(time.monotonic() - self.t0, 2)
        if status == S.DONE:
            jobs.finish(job_id, "done")
            self.log(f"[{self.worker_id}] done {job_id[-12:]} {seconds}s")
            return
        reasons = "; ".join(f"{stage}: {why}" for stage, (_r, why) in self.failures.items()) or "a stage did not run"
        if status == "pending":
            outcome = jobs.retry_or_fail(job_id, reasons, True, self.settings.max_attempts)
        else:
            jobs.finish(job_id, "failed", error=reasons[:400])
            outcome = "failed"
        self.log(f"[{self.worker_id}] {outcome} {job_id[-12:]} ({reasons[:120]})")


def run_worker(
    kind: str,
    worker_id: str,
    process_fn: Callable[[JobContext], Outcome],
    settings: Optional[BatchSettings] = None,
    once: bool = True,
    limit: Optional[int] = None,
    log: Callable[[str], None] = print,
    extract_images_fn: Optional[Callable[[JobContext, Dict[str, Any]], StepResult]] = None,
    persister: Any = None,
    object_store: Optional[fileserver.ObjectStore] = None,
    doc_converter: Optional[Callable[[bytes], bytes]] = None,
) -> int:
    """Process jobs of one kind. ``process_fn`` is the OCR stage; ``extract_images_fn`` (IR) cuts the photographs out of the
    original; ``persister`` (default: a ``DbPersister``, created only when auto-persist is switched on) loads results into the
    database; ``object_store`` is the MinIO client (default: the one built from the settings)."""
    settings = settings or load_settings()
    jobs = JobStore(settings.jobs_db)
    stop = threading.Event()
    try:
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ValueError, OSError):  # not in the main thread
        pass
    work = settings.work_dir / worker_id
    work.mkdir(parents=True, exist_ok=True)
    if persister is None and settings.auto_persist_enabled:
        from ocr_batch.persist import DbPersister

        persister = DbPersister(settings, kind)
    handled = 0

    try:
        while not stop.is_set():
            if limit is not None and handled >= limit:
                break
            job = jobs.claim(kind, worker_id, settings.max_attempts)
            if job is None:
                if once:
                    break
                time.sleep(5)
                continue
            handled += 1
            job_id = job["job_id"]
            last_progress = [time.time()]
            beating = threading.Event()

            def touch() -> None:
                last_progress[0] = time.time()

            def beat(job_id=job_id, last_progress=last_progress, beating=beating) -> None:
                while not beating.wait(30):
                    # keep the claim alive only while the job is still making progress; a hung page lets it go stale
                    if time.time() - last_progress[0] < settings.job_timeout_seconds:
                        jobs.heartbeat(job_id)

            threading.Thread(target=beat, daemon=True).start()
            try:
                _Run(jobs, settings, kind, worker_id, job, process_fn, extract_images_fn, persister, object_store, log,
                     touch, doc_converter).execute()
            except Exception as exc:  # noqa: BLE001 - a bad file must never stop the worker
                status = jobs.retry_or_fail(job_id, _safe_error(exc), True, settings.max_attempts)
                log(f"[{worker_id}] error -> {status}: {_safe_error(exc)}")
                if os.environ.get("BATCH_DEBUG"):
                    traceback.print_exc()
            finally:
                beating.set()
                for p in work.iterdir():  # nothing of the original is ever here; this only clears scratch the OCR libraries left
                    try:
                        p.unlink()
                    except OSError:
                        pass
    finally:
        if persister is not None and hasattr(persister, "close"):
            persister.close()
    return handled
