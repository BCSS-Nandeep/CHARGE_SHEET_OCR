"""Supervisor: starts the IR workers and the charge-sheet workers at the same time, watches them, restarts the ones that
die or hang, and stops when both queues are empty. It never touches the DOPAMS database (only ``manifest`` reads it).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from ocr_batch.config import ROOT, BatchSettings
from ocr_batch.jobs import JobStore

CS_DIR = ROOT / "vendor" / "charge_sheet_ocr"


def add_local(store: JobStore, kind: str, folder: Path) -> int:
    """Queue every PDF / DOCX under ``folder`` (for trying the pipeline on files you already have)."""
    rows = []
    for p in sorted(folder.rglob("*")):
        if p.is_file() and p.suffix.lower() in (".pdf", ".docx"):
            jid = "local:" + hashlib.sha1(str(p.resolve()).encode()).hexdigest()[:16]
            rows.append({"job_id": jid, "kind": kind, "source_path": str(p.resolve()), "source_mode": "local",
                         "meta": {"local_name": p.name}})
    return store.add_many(rows)


def _env_for_workers(settings: BatchSettings, n_workers: int) -> Dict[str, str]:
    from ocr_batch.config import apply_worker_service_env

    threads = str(max(1, settings.cpu_budget // max(1, n_workers)))
    env = dict(os.environ)
    apply_worker_service_env(env)  # OCR_REMOTE / VLM / LLM from .env.batch (CS cwd has no .env)
    for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "CPU_NUM_THREADS"):
        env[k] = threads
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _spawn(kind: str, name: str, settings: BatchSettings, env: Dict[str, str]) -> subprocess.Popen:
    log_dir = settings.data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    out = open(log_dir / f"{name}.log", "ab")
    if kind == "ir":
        cmd = [settings.ir_python or sys.executable, "-m", "ocr_batch.ir_worker", "--id", name]
        cwd = ROOT
        e = {**env, "PYTHONPATH": str(ROOT)}
    else:
        cmd = [settings.cs_python, "-m", "ocr_batch.cs_worker", "--id", name]
        cwd = CS_DIR
        # Vendored charge_sheet ``app`` must precede repo-root IR ``app``.
        e = {**env, "PYTHONPATH": os.pathsep.join((str(CS_DIR), str(ROOT)))}
    return subprocess.Popen(cmd, cwd=str(cwd), env=e, stdout=out, stderr=subprocess.STDOUT)


def run(settings: BatchSettings, ir_workers: int, cs_workers: int, poll: float = 15.0, log=print) -> None:
    store = JobStore(settings.jobs_db)
    if cs_workers and not settings.cs_python:
        log("charge-sheet interpreter not found (set CS_WORKER_PYTHON); running IR workers only")
        cs_workers = 0
    env = _env_for_workers(settings, ir_workers + cs_workers)
    procs: Dict[str, subprocess.Popen] = {}
    started_at: Dict[str, float] = {}
    quick_exits: Dict[str, int] = {}
    wanted = [("ir", f"ir-{i}") for i in range(1, ir_workers + 1)] + [("cs", f"cs-{i}") for i in range(1, cs_workers + 1)]
    threads = env["OMP_NUM_THREADS"]
    log(f"starting {ir_workers} IR + {cs_workers} charge-sheet workers, {threads} CPU thread(s) each")
    last_line = 0.0
    try:
        while True:
            store.fail_exhausted(settings.max_attempts)
            # a worker that stopped heartbeating (hung page, dead process) loses its job; kill it so it restarts clean
            limit = settings.job_timeout_seconds + 60
            now = time.time()
            for row in store.running_workers():
                if now - (row["heartbeat_at"] or now) > limit:
                    p = procs.get(row["worker"])
                    if p is not None and p.poll() is None:
                        log(f"{row['worker']} made no progress for {limit}s: restarting it")
                        p.terminate()
            store.requeue_stale(limit, settings.max_attempts)

            for name, p in list(procs.items()):
                if p.poll() is not None:
                    quick = (time.time() - started_at[name]) < 20
                    quick_exits[name] = quick_exits.get(name, 0) + 1 if quick else 0
                    del procs[name]

            stats = store.stats()
            pending = {k: stats.get(k, {}).get("pending", 0) for k in ("ir", "cs")}
            running = {k: stats.get(k, {}).get("running", 0) for k in ("ir", "cs")}
            for kind, name in wanted:
                if name in procs or pending[kind] == 0:
                    continue
                if quick_exits.get(name, 0) >= 5:
                    continue  # keeps dying at start: see data/batch/logs/<name>.log
                procs[name] = _spawn(kind, name, settings, env)
                started_at[name] = time.time()

            if time.time() - last_line >= poll:
                last_line = time.time()
                log(status_line(store))
            idle = not procs and sum(pending.values()) == 0 and sum(running.values()) == 0
            stuck = not procs and sum(pending.values()) > 0  # nothing can start (workers keep failing)
            if idle or stuck:
                if stuck:
                    log("no worker could be started for the remaining jobs; see the worker logs")
                break
            time.sleep(2)
    except KeyboardInterrupt:
        log("stopping workers ...")
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
        store.release_running("ir-")
        store.release_running("cs-")
    log(status_line(store))


def status_line(store: JobStore) -> str:
    st = store.stats()
    parts = []
    for kind in ("ir", "cs"):
        s = st.get(kind, {})
        if s:
            parts.append(f"{kind}: " + " ".join(f"{k}={v}" for k, v in sorted(s.items())))
    failed: Dict[str, int] = {}  # which STAGE the failures are in tells what to fix (key, database, upload key ...)
    for stage_counts in store.stage_stats().values():
        for stage, counts in stage_counts.items():
            if counts.get("failed"):
                failed[stage] = failed.get(stage, 0) + counts["failed"]
    if failed:
        parts.append("failed stages: " + " ".join(f"{k}={v}" for k, v in sorted(failed.items())))
    rate = recent_rate(store)
    eta = ""
    pend = sum(st.get(k, {}).get("pending", 0) + st.get(k, {}).get("running", 0) for k in st)
    if rate > 0 and pend:
        eta = f" | {rate * 60:.1f} files/min, about {pend / rate / 3600:.1f} h left"
    return " | ".join(parts) + eta


def recent_rate(store: JobStore, window: int = 600) -> float:
    """Files finished per second over the last ``window`` seconds."""
    with store._conn() as c:  # noqa: SLF001
        n = c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('done','duplicate','unsupported','failed') AND finished_at>?",
                      (time.time() - window,)).fetchone()[0]
        first = c.execute("SELECT MIN(started_at) FROM jobs WHERE finished_at>?", (time.time() - window,)).fetchone()[0]
    if not n or not first:
        return 0.0
    return n / max(30.0, time.time() - first)


def report(store: JobStore) -> Dict[str, object]:
    """Counts only: outcome by kind, IR confidence levels, charge-sheet cross-check hit rate, timing."""
    out: Dict[str, object] = {"jobs": store.stats(), "timing": store.timing()}
    conf: Dict[str, int] = {}
    cs_all = cs_n = 0
    with store._conn() as c:  # noqa: SLF001
        for kind, summary in c.execute("SELECT kind, summary_json FROM jobs WHERE status='done' AND summary_json IS NOT NULL"):
            try:
                s = json.loads(summary)
            except ValueError:
                continue
            if kind == "ir":
                conf[s.get("confidence", "?")] = conf.get(s.get("confidence", "?"), 0) + 1
            else:
                found = s.get("cctns_values_found") or {}
                if found:
                    cs_n += 1
                    cs_all += 1 if all(found.values()) else 0
    out["ir_confidence"] = conf
    out["cs_cctns_values_all_found"] = {"files_with_values_to_check": cs_n, "all_found": cs_all}
    out["stages"] = store.stage_stats()  # {kind: {stage: {pending|done|failed|skipped: n}}}
    loaded: Dict[str, int] = {}
    photos: Dict[str, int] = {}
    with store._conn() as c:  # noqa: SLF001
        for (raw,) in c.execute("SELECT persist_json FROM jobs WHERE persist_json IS NOT NULL"):
            try:
                p = json.loads(raw)
            except ValueError:
                continue
            for bucket, what in ((loaded, p.get("action") or p.get("status")), (photos, p.get("image"))):
                if what:
                    bucket[str(what)] = bucket.get(str(what), 0) + 1
    out["loaded_into_database"] = loaded  # what the loader did per file: fill_existing, stage_new, flag_ambiguous, already_loaded, stored ...
    out["photographs"] = photos           # uploaded / stored / no_image / already_stored / skipped_no_ir54_row
    return out
