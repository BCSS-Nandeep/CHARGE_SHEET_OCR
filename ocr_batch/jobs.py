"""Durable job queue in SQLite (WAL) shared by the runner and every worker process. Standard library only.

One row per file. A worker claims a row atomically, heartbeats while it works, and finishes it. A row whose worker died
is put back by ``requeue_stale``. Nothing here holds document text: results go to files under the output folder.

Each row also carries one status per stage (``ocr_batch.stages``): ``fetch_status``, ``ocr_status``, ``ocr_persist_status`` and,
for interrogation reports, ``images_extract_status``, ``images_upload_status``, ``images_db_status``. The job's ``status`` is the
roll-up. A row claimed again resumes at the first stage that is not settled, so a retry never repeats finished work.
Databases made before the stage columns existed are upgraded in place when the store is opened.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from ocr_batch import stages as S

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id        TEXT PRIMARY KEY,          -- media_id (or local:<sha>) : one file
  kind          TEXT NOT NULL,             -- 'ir' | 'cs'
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending|running|done|failed|unsupported|duplicate|skipped
  priority      INTEGER NOT NULL DEFAULT 0,
  source_path   TEXT,                      -- path on the file server, or a local path
  source_mode   TEXT NOT NULL DEFAULT 'server',   -- 'server' | 'local'
  meta_json     TEXT NOT NULL DEFAULT '{}',-- ids + the CCTNS values used to cross-check the OCR (no OCR text)
  attempts      INTEGER NOT NULL DEFAULT 0,
  worker        TEXT,
  sha256        TEXT,
  size_bytes    INTEGER,
  detected_kind TEXT,
  pages         INTEGER,
  seconds       REAL,
  summary_json  TEXT,                      -- small outcome summary (status, flags, counts)
  result_path   TEXT,                      -- result folder, relative to the output dir
  error         TEXT,
  heartbeat_at  REAL,
  started_at    REAL,
  finished_at   REAL,
  created_at    REAL NOT NULL DEFAULT (strftime('%s','now')),
  fetch_status          TEXT,              -- per stage: NULL/pending | done | failed | skipped   (see ocr_batch.stages)
  ocr_status            TEXT,
  ocr_persist_status    TEXT,
  images_extract_status TEXT,              -- interrogation reports only
  images_upload_status  TEXT,
  images_db_status      TEXT,
  stage_errors_json     TEXT,              -- {"stage": "short reason"} of the stages that failed (no document text)
  persist_json          TEXT               -- what loading into the database did (action, counts; no personal data)
);
CREATE INDEX IF NOT EXISTS jobs_pick ON jobs(kind, status, priority DESC, created_at);
CREATE INDEX IF NOT EXISTS jobs_sha ON jobs(sha256);
"""

# columns added after the first version of the queue (an existing jobs.db gets them with ALTER TABLE)
_STAGE_COLUMNS = {**{S.column(s): "TEXT" for s in S.STAGES}, "stage_errors_json": "TEXT", "persist_json": "TEXT"}
_FINISH_FIELDS = {"sha256", "size_bytes", "detected_kind", "pages", "seconds", "summary_json", "result_path", "error", "persist_json"}


class JobStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """Add the stage columns to a queue made before they existed, and give its finished jobs the stage states they imply."""
        c.execute("BEGIN IMMEDIATE")  # one process upgrades; the others wait, then find nothing to do
        try:
            have = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
            missing = [col for col in _STAGE_COLUMNS if col not in have]
            for col in missing:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {_STAGE_COLUMNS[col]}")
            if missing:
                c.execute("UPDATE jobs SET fetch_status='done', ocr_status='done' WHERE status='done'")
                c.execute("UPDATE jobs SET images_extract_status='done' WHERE status='done' AND kind='ir'")  # extracted inside the OCR step then
                c.execute("UPDATE jobs SET fetch_status='done', ocr_status='skipped' WHERE status IN ('duplicate','unsupported')")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=60, isolation_level=None)  # autocommit; we BEGIN explicitly
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=60000")
        try:
            yield conn
        finally:
            conn.close()

    # ---- producing ---------------------------------------------------------------------------------------------
    def add_many(self, rows: List[Dict[str, Any]]) -> int:
        """Insert jobs that do not exist yet (re-running the manifest never resets finished work)."""
        added = 0
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            for r in rows:
                cur = c.execute(
                    "INSERT OR IGNORE INTO jobs(job_id, kind, source_path, source_mode, meta_json, priority) "
                    "VALUES (?,?,?,?,?,?)",
                    (r["job_id"], r["kind"], r["source_path"], r.get("source_mode", "server"),
                     json.dumps(r.get("meta") or {}, ensure_ascii=False), int(r.get("priority", 0))),
                )
                added += cur.rowcount
            c.execute("COMMIT")
        return added

    # ---- consuming ---------------------------------------------------------------------------------------------
    def claim(self, kind: str, worker: str, max_attempts: int) -> Optional[sqlite3.Row]:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM jobs WHERE kind=? AND status='pending' AND attempts<? "
                "ORDER BY priority DESC, created_at, job_id LIMIT 1",
                (kind, max_attempts),
            ).fetchone()
            if row is None:
                c.execute("COMMIT")
                return None
            now = time.time()
            c.execute(
                "UPDATE jobs SET status='running', worker=?, attempts=attempts+1, started_at=?, heartbeat_at=?, error=NULL "
                "WHERE job_id=?",
                (worker, now, now, row["job_id"]),
            )
            fresh = c.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            c.execute("COMMIT")
            return fresh

    def heartbeat(self, job_id: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET heartbeat_at=? WHERE job_id=?", (time.time(), job_id))

    def finish(self, job_id: str, status: str, **fields: Any) -> None:
        cols = {k: v for k, v in fields.items() if k in _FINISH_FIELDS}
        sets = ", ".join(f"{k}=?" for k in cols)
        args = list(cols.values())
        with self._conn() as c:
            c.execute(
                f"UPDATE jobs SET status=?, finished_at=?, heartbeat_at=?{', ' + sets if sets else ''} WHERE job_id=?",
                [status, time.time(), time.time(), *args, job_id],
            )

    def update_fields(self, job_id: str, **fields: Any) -> None:
        """Record facts about the file / result while the job is still running (the status is not touched)."""
        cols = {k: v for k, v in fields.items() if k in _FINISH_FIELDS}
        if not cols:
            return
        with self._conn() as c:
            c.execute(f"UPDATE jobs SET {', '.join(f'{k}=?' for k in cols)}, heartbeat_at=? WHERE job_id=?",
                      [*cols.values(), time.time(), job_id])

    def set_stage(self, job_id: str, stage: str, status: str, error: Optional[str] = None) -> None:
        """Record the outcome of ONE stage. ``error`` (a short reason, never document text) is kept per stage; a settled stage
        clears its own error."""
        col = S.column(stage)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT stage_errors_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            errors: Dict[str, str] = {}
            if row and row["stage_errors_json"]:
                try:
                    errors = json.loads(row["stage_errors_json"])
                except ValueError:
                    errors = {}
            if error and status == S.FAILED:
                errors[stage] = error[:300]
            else:
                errors.pop(stage, None)
            c.execute(f"UPDATE jobs SET {col}=?, stage_errors_json=?, heartbeat_at=? WHERE job_id=?",
                      (status, json.dumps(errors) if errors else None, time.time(), job_id))
            c.execute("COMMIT")

    def get(self, job_id: str) -> Optional[sqlite3.Row]:
        with self._conn() as c:
            return c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()

    def retry_or_fail(self, job_id: str, error: str, retryable: bool, max_attempts: int) -> str:
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT attempts FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            attempts = row["attempts"] if row else max_attempts
            status = "pending" if (retryable and attempts < max_attempts) else "failed"
            c.execute(
                "UPDATE jobs SET status=?, error=?, finished_at=?, heartbeat_at=? WHERE job_id=?",
                (status, error[:400], time.time(), time.time(), job_id),
            )
            c.execute("COMMIT")
            return status

    def find_done_by_sha(self, sha256: str, exclude_job: str) -> Optional[str]:
        with self._conn() as c:
            row = c.execute(
                "SELECT job_id FROM jobs WHERE sha256=? AND status='done' AND job_id<>? LIMIT 1", (sha256, exclude_job)
            ).fetchone()
            return row["job_id"] if row else None

    def set_sha(self, job_id: str, sha256: str, size: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET sha256=?, size_bytes=? WHERE job_id=?", (sha256, size, job_id))

    # ---- supervision -------------------------------------------------------------------------------------------
    def requeue_stale(self, older_than_seconds: int, max_attempts: int) -> int:
        cutoff = time.time() - older_than_seconds
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute(
                "UPDATE jobs SET status=CASE WHEN attempts<? THEN 'pending' ELSE 'failed' END, "
                "error=COALESCE(error,'worker stopped before finishing') "
                "WHERE status='running' AND heartbeat_at<?",
                (max_attempts, cutoff),
            )
            c.execute("COMMIT")
            return cur.rowcount

    def fail_exhausted(self, max_attempts: int) -> int:
        """Pending jobs that used all their attempts will never be claimed: mark them failed so the run can end."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status='failed', error=COALESCE(error,'gave up after repeated attempts') "
                "WHERE status='pending' AND attempts>=?", (max_attempts,))
            return cur.rowcount

    def requeue_failed(self, kind: Optional[str] = None, stage: Optional[str] = None, include_pending: bool = False) -> int:
        """Put failed jobs back in the queue. A job resumes at its first unsettled stage, so finished stages are never repeated.

        * no ``stage``: every failed job; its failed stages become pending, its finished stages stay finished.
        * ``stage``: only the jobs in which THAT stage failed; that stage and the ones derived from it start again. ``ocr`` (or
          ``fetch``) starts the whole file again.
        * ``include_pending``: also the jobs whose OCR is done but that stage never ran (results made before
          ``BATCH_AUTO_PERSIST`` was switched on, a photograph upload that was not configured yet).
        """
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            where, args = [], []
            if kind:
                where.append("kind=?")
                args.append(kind)
            if stage is None:
                where.append("status='failed'")
                reset = [s for s in S.STAGES]
                reset_sql = ", ".join(f"{S.column(s)}=CASE WHEN {S.column(s)}='failed' THEN NULL ELSE {S.column(s)} END" for s in reset)
            else:
                col = S.column(stage)  # validates the name
                if stage in S.IR_ONLY:
                    where.append("kind='ir'")
                if include_pending:
                    where.append(f"((status='failed' AND {col}='failed') OR (status IN ('done','failed') AND ocr_status='done' "
                                 f"AND COALESCE({col},'pending')='pending'))")
                else:
                    where.append(f"status='failed' AND {col}='failed'")
                redo = S.STAGES if stage in ("fetch", "ocr") else (stage, *S.DOWNSTREAM[stage])  # OCR needs the original again
                reset_sql = ", ".join(f"{S.column(s)}=NULL" for s in redo)
            cur = c.execute(f"UPDATE jobs SET status='pending', attempts=0, error=NULL, stage_errors_json=NULL, {reset_sql} "
                            f"WHERE {' AND '.join(where)}", args)
            c.execute("COMMIT")
            return cur.rowcount

    def stage_stats(self) -> Dict[str, Dict[str, Dict[str, int]]]:
        """{kind: {stage: {status: count}}} over the jobs that reached the stage (pending = not run yet, for jobs still in the queue)."""
        out: Dict[str, Dict[str, Dict[str, int]]] = {}
        with self._conn() as c:
            for kind in ("ir", "cs"):
                for stage in S.applicable(kind):
                    col = S.column(stage)
                    for r in c.execute(f"SELECT COALESCE({col},'pending') st, COUNT(*) n FROM jobs WHERE kind=? "
                                       f"AND status NOT IN ('duplicate','unsupported') GROUP BY 1", (kind,)):
                        out.setdefault(kind, {}).setdefault(stage, {})[r["st"]] = r["n"]
        return out

    def running_workers(self) -> List[sqlite3.Row]:
        with self._conn() as c:
            return c.execute("SELECT worker, job_id, heartbeat_at, started_at FROM jobs WHERE status='running'").fetchall()

    def release_running(self, worker_prefix: str) -> int:
        """Put back what a worker that is being stopped was holding."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET status='pending', error='worker stopped' WHERE status='running' AND worker LIKE ?",
                (worker_prefix + "%",),
            )
            return cur.rowcount

    def stats(self) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = {}
        with self._conn() as c:
            for r in c.execute("SELECT kind, status, COUNT(*) n FROM jobs GROUP BY kind, status"):
                out.setdefault(r["kind"], {})[r["status"]] = r["n"]
        return out

    def timing(self) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        with self._conn() as c:
            for r in c.execute(
                "SELECT kind, COUNT(*) n, AVG(seconds) avg_s, SUM(pages) pages FROM jobs WHERE status='done' GROUP BY kind"
            ):
                out[r["kind"]] = {"done": r["n"], "avg_seconds": round(r["avg_s"] or 0, 2), "pages": r["pages"] or 0}
        return out

    def rows(self, status: Optional[str] = None, kind: Optional[str] = None, limit: int = 100) -> List[sqlite3.Row]:
        q, args = "SELECT * FROM jobs WHERE 1=1", []
        if status:
            q += " AND status=?"; args.append(status)
        if kind:
            q += " AND kind=?"; args.append(kind)
        q += " ORDER BY finished_at DESC LIMIT ?"; args.append(limit)
        with self._conn() as c:
            return c.execute(q, args).fetchall()
